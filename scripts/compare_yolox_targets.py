"""Compare CPU and OpenVINO GPU detections on explicitly supplied local images.

The manifest contains an images array with path, sha256 and tags for each
authorized image. No downloads, camera access or image copies are performed.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from diagnostic_cli import SafeArgumentParser, run_safely, safe_tags
from keystone_perception.model_assets import YOLOX_SHA256

from keystone.aiport_detector import YoloxDetector
from keystone.config import AccelerationConfig


def load_manifest(root: Path) -> list[tuple[Path, list[str]]]:
    root = root.resolve()
    manifest = root / "manifest.json"
    if not manifest.exists():
        return []
    entries = json.loads(manifest.read_text(encoding="utf-8"))["images"]
    found = []
    for entry in entries:
        relative = Path(entry["path"])
        path = root / relative
        if (
            relative.is_absolute()
            or ".." in relative.parts
            or path.resolve() != path
            or not path.is_file()
        ):
            raise ValueError("Sample paths must be regular files within the sample directory")
        with path.open("rb") as handle:
            digest = hashlib.file_digest(handle, "sha256").hexdigest()
        if digest != entry["sha256"].lower():
            raise ValueError("Sample SHA256 mismatch")
        tags = entry.get("tags", [])
        if not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags):
            raise ValueError("Sample tags must be a list of strings")
        found.append((path, tags))
    return found


def iou(a, b):
    overlap = max(0, min(a[2], b[2]) - max(a[0], b[0])) * max(0, min(a[3], b[3]) - max(a[1], b[1]))
    area_a = max(0, a[2] - a[0]) * max(0, a[3] - a[1])
    area_b = max(0, b[2] - b[0]) * max(0, b[3] - b[1])
    return overlap / (area_a + area_b - overlap) if area_a + area_b > overlap else 0.0


def compare(cpu, gpu, threshold):
    candidates = sorted(
        (
            (iou(a.box_norm, b.box_norm), i, j)
            for i, a in enumerate(cpu)
            for j, b in enumerate(gpu)
            if (a.object_type, a.subclass) == (b.object_type, b.subclass)
        ),
        reverse=True,
    )
    used_cpu, used_gpu, matches = set(), set(), []
    for overlap, i, j in candidates:
        if overlap < 0.5 or i in used_cpu or j in used_gpu:
            continue
        used_cpu.add(i)
        used_gpu.add(j)
        matches.append(
            dict(
                category=cpu[i].object_type,
                iou=overlap,
                confidence_delta=gpu[j].confidence - cpu[i].confidence,
                near_threshold=min(
                    abs(cpu[i].confidence - threshold), abs(gpu[j].confidence - threshold)
                )
                <= 0.05,
            )
        )
    return dict(
        matches=matches, cpu_only=len(cpu) - len(used_cpu), gpu_only=len(gpu) - len(used_gpu)
    )


def main():
    parser = SafeArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=Path, required=True)
    parser.add_argument("--model-dir", type=Path, required=True)
    parser.add_argument("--threshold", type=float, default=0.55)
    args = parser.parse_args()
    if not 0 <= args.threshold <= 1:
        parser.error("threshold must be between 0 and 1")
    samples = load_manifest(args.samples)
    if not samples:
        print(json.dumps({"status": "INSUFFICIENT", "samples": 0}))
        return
    with (args.model_dir / "yolox_tiny.onnx").open("rb") as model:
        if hashlib.file_digest(model, "sha256").hexdigest() != YOLOX_SHA256["yolox_tiny"]:
            raise ValueError("YOLOX Tiny SHA256 mismatch")
    detectors = []
    for provider in ("cpu", "openvino"):
        obj = YoloxDetector(
            model_dir=args.model_dir,
            auto_download=False,
            threads=1,
            confidence_threshold=args.threshold,
            acceleration=AccelerationConfig(
                enabled=True,
                provider=provider,
                openvino_device="GPU",
                openvino_precision="FP32",
                openvino_onnx_backend="openvino",
                openvino_cache_dir="/tmp/keystone-compare-ov",
            ),
        )
        obj._load_sync()
        detectors.append(obj)
    if "GPU" not in detectors[1].active_provider:
        raise RuntimeError("OpenVINO GPU was not activated")
    results = []
    for index, (path, tags) in enumerate(samples):
        data = path.read_bytes()
        cpu, gpu = (obj._detect_sync(data) for obj in detectors)
        if "GPU" not in detectors[1].active_provider:
            raise RuntimeError("GPU fell back during comparison")
        results.append(dict(index=index, tags=safe_tags(tags), **compare(cpu, gpu, args.threshold)))
    print(
        json.dumps(dict(status="MEASURED", samples=len(results), results=results), allow_nan=False)
    )


if __name__ == "__main__":
    run_safely(main)
