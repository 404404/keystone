"""Local license plate recognition (plate detector + plate OCR) for native UniFi Protect LPR.

Pure ONNX pipeline (``onnxruntime`` + ``numpy`` + ``Pillow``), shared by the AI Key worker
(``supportLicensePlateRecognition`` / ``recognize-anything`` ``lpr`` multipart part) and the
virtual AI Port (``EventSmartDetect`` vehicle ``matchedName``).

Models (both permissively licensed, downloaded at runtime, SHA-256 pinned, never in git):

* Plate detector: YOLOX (Megvii-BaseDetection/YOLOX, Apache-2.0) single-class plate detectors.
  ``yolox_tiny`` = open-lpr ``plate_yolox_tiny_640.onnx`` (faisalthaheem/open-lpr-models,
  Apache-2.0, trained with the YOLOX codebase; Ultralytics/GPL YOLO code is not used).
  ``yolox_s`` = Autolane ``yolox_plates_s.onnx`` (autolane/yolox-s-alpr, Apache-2.0, YOLOX-S
  fine-tuned on ~20k US plates).
* Plate OCR: fast-plate-ocr ``cct-*-v2-global`` (ankandrew/fast-plate-ocr, MIT): fixed 10-slot
  classifier over ``0-9A-Z_``; input uint8 RGB NHWC ``[N, 64, 128, 3]``; outputs ``plate``
  ``[N, 10, 37]`` softmax probabilities and ``region`` ``[N, 66]``.

The YOLOv9 plate detectors from ankandrew/open-image-models are intentionally NOT used: their
maintainer confirmed they were trained/exported with a fork of the GPL-3.0 WongKinYiu/yolov9 code.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import time
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING, Any

import numpy as np
from PIL import Image

if TYPE_CHECKING:
    from .config import AccelerationConfig, LprConfig

from .ort_runtime import create_onnx_session, session_provider_label

LOG = logging.getLogger(__name__)

USER_AGENT = "keystone-lpr/1.0"

# Plate snapshot tracker IDs uploaded in the ``lpr`` multipart part. Kept far away from Protect's
# own tracker IDs, the ``ram`` searchSnapshots keys, and face snapshots (910_000+).
LPR_TRACKER_ID_BASE = 920_000
# AI Port stops re-scanning a vehicle track once a read at least this confident is locked in.
LPR_LOCK_CONFIDENCE = 0.88
LPR_TOP_K = 3


@dataclass(frozen=True)
class LprModelSpec:
    key: str
    filename: str
    url: str
    sha256: str
    size: int
    license: str
    source: str
    input_size: int = 640
    decoded: bool = True  # YOLOX export already applied grid/stride decoding


# --------------------------------------------------------------------------------------------
# Pinned plate detectors. Hugging Face ``resolve/<commit>`` URLs are immutable.
# --------------------------------------------------------------------------------------------
_OPEN_LPR_COMMIT = "aed0df35ec2891c5a90437041ebeadb592cc516b"
_AUTOLANE_COMMIT = "72332940134a1afd244576e09f84dc8fe94414a2"

PLATE_DETECTORS: dict[str, LprModelSpec] = {
    "yolox_tiny": LprModelSpec(
        key="yolox_tiny",
        filename="plate_yolox_tiny_640.onnx",
        url=(
            "https://huggingface.co/faisalthaheem/open-lpr-models/resolve/"
            f"{_OPEN_LPR_COMMIT}/onnx/plate_yolox_tiny_640.onnx"
        ),
        sha256="e5350bb2152eb44fa129b2438d1e39bbbf3c27accfe51cd893ce6e17d028d0b9",
        size=20_183_226,
        license="Apache-2.0",
        source=f"faisalthaheem/open-lpr-models@{_OPEN_LPR_COMMIT[:12]}",
        decoded=True,
    ),
    "yolox_s": LprModelSpec(
        key="yolox_s",
        filename="yolox_plates_s.onnx",
        url=(
            "https://huggingface.co/autolane/yolox-s-alpr/resolve/"
            f"{_AUTOLANE_COMMIT}/yolox_plates_s.onnx"
        ),
        sha256="f9302f8c9a951861cf5e1266951d3962ce299b6636e73fa32032ffe38fe90ee7",
        size=35_753_707,
        license="Apache-2.0",
        source=f"autolane/yolox-s-alpr@{_AUTOLANE_COMMIT[:12]}",
        decoded=False,
    ),
}

# --------------------------------------------------------------------------------------------
# Pinned plate OCR models (GitHub release assets, immutability enforced by SHA-256; the digests
# match the release's published asset digests).
# --------------------------------------------------------------------------------------------
_FPO_RELEASE = "https://github.com/ankandrew/fast-plate-ocr/releases/download/arg-plates"

PLATE_OCR_MODELS: dict[str, LprModelSpec] = {
    "cct_s_v2": LprModelSpec(
        key="cct_s_v2",
        filename="cct_s_v2_global.onnx",
        url=f"{_FPO_RELEASE}/cct_s_v2_global.onnx",
        sha256="384bbbd2cea3ef54761d3df70822ef3a349ee1a112aeafddbe0e3ba06bc6e47b",
        size=5_262_230,
        license="MIT",
        source="ankandrew/fast-plate-ocr@arg-plates",
    ),
    "cct_xs_v2": LprModelSpec(
        key="cct_xs_v2",
        filename="cct_xs_v2_global.onnx",
        url=f"{_FPO_RELEASE}/cct_xs_v2_global.onnx",
        sha256="8031afb5fdc6b4d80462c9d542f1284ebd2cfddf5dbacd62609848d7e2855f44",
        size=3_344_292,
        license="MIT",
        source="ankandrew/fast-plate-ocr@arg-plates",
    ),
}

# cct_*_v2_global_plate_config.yaml (identical for s/xs)
OCR_ALPHABET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ_"
OCR_PAD_CHAR = "_"
OCR_MAX_SLOTS = 10
OCR_IMG_H = 64
OCR_IMG_W = 128

DEFAULT_DETECTOR = "yolox_tiny"
DEFAULT_OCR_MODEL = "cct_s_v2"


def normalize_detector(name: str) -> str:
    key = (name or DEFAULT_DETECTOR).strip().lower().replace("-", "_")
    if key not in PLATE_DETECTORS:
        raise ValueError(f"lpr.detector must be one of {sorted(PLATE_DETECTORS)} (got {name!r})")
    return key


def normalize_ocr_model(name: str) -> str:
    key = (name or DEFAULT_OCR_MODEL).strip().lower().replace("-", "_")
    if key not in PLATE_OCR_MODELS:
        raise ValueError(f"lpr.ocr_model must be one of {sorted(PLATE_OCR_MODELS)} (got {name!r})")
    return key


# --------------------------------------------------------------------------------------------
# Text helpers
# --------------------------------------------------------------------------------------------


def normalize_plate_text(raw: str, *, min_chars: int = 3, max_chars: int = 10) -> str:
    """Uppercase alphanumerics only; ``""`` for too-short/too-long or single-repeated-char noise."""
    text = "".join(ch for ch in str(raw or "").upper() if ch.isascii() and ch.isalnum())
    if not min_chars <= len(text) <= max_chars:
        return ""
    if len(set(text)) == 1:
        return ""
    return text


def plate_names_top_k(candidates: Sequence[tuple[str, float]]) -> list[str]:
    """Protect ``namesTopK``: flat ``[plate1, "0.920000", plate2, "0.051000", ...]`` (strings only)."""
    out: list[str] = []
    for name, conf in candidates:
        out.append(str(name))
        out.append(f"{float(conf):.6f}")
    return out


def plate_top_k_candidates(candidates: Sequence[tuple[str, float]]) -> list[dict[str, Any]]:
    """Protect ``topKCandidate``: ``[{"name": plate, "confidence": 0..1 float}, ...]``."""
    return [
        {"name": str(name), "confidence": round(float(conf), 6)} for name, conf in candidates
    ]


def plate_recognition_attrs(
    object_type: str,
    text: str,
    candidates: Sequence[tuple[str, float]],
    *,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Attribute block understood by Protect's ``VehicleRecognizer`` (``matchedName`` etc.)."""
    attrs: dict[str, Any] = {
        "matchedName": text,
        "namesTopK": plate_names_top_k(candidates),
        "objectType": object_type,
        "topKCandidate": plate_top_k_candidates(candidates),
    }
    if extra:
        attrs.update(extra)
    return attrs


def decode_plate_slots(
    probs: np.ndarray,
    *,
    top_k: int = LPR_TOP_K,
    beam_width: int = 8,
    min_chars: int = 3,
    max_chars: int = 10,
) -> list[tuple[str, float]]:
    """Beam-search the per-slot softmax ``[slots, len(alphabet)]`` into top-K plate strings.

    Confidence is the geometric mean of the chosen slot probabilities (pad slots included,
    so the predicted *length* is part of the confidence). Candidates that normalize to the
    same text are merged (highest confidence wins); invalid strings are dropped.
    """
    p = np.asarray(probs, dtype=np.float64)
    if p.ndim != 2 or p.shape[1] != len(OCR_ALPHABET):
        raise ValueError(f"unexpected OCR output shape {p.shape}")
    logp = np.log(np.clip(p, 1e-9, 1.0))
    beams: list[tuple[float, str]] = [(0.0, "")]
    per_slot = min(len(OCR_ALPHABET), max(2, beam_width))
    for slot in range(p.shape[0]):
        top = np.argsort(-logp[slot])[:per_slot]
        grown = [(score + float(logp[slot, ci]), seq + OCR_ALPHABET[ci]) for score, seq in beams for ci in top]
        grown.sort(key=lambda b: -b[0])
        beams = grown[:beam_width]
    n_slots = max(1, p.shape[0])
    merged: dict[str, float] = {}
    for score, seq in beams:
        text = normalize_plate_text(seq.replace(OCR_PAD_CHAR, ""), min_chars=min_chars, max_chars=max_chars)
        if not text:
            continue
        conf = math.exp(score / n_slots)
        if conf > merged.get(text, -1.0):
            merged[text] = conf
    ranked = sorted(merged.items(), key=lambda kv: -kv[1])
    return [(t, float(c)) for t, c in ranked[: max(1, top_k)]]


# --------------------------------------------------------------------------------------------
# Results
# --------------------------------------------------------------------------------------------


@dataclass
class PlateDetection:
    text: str
    confidence: float  # OCR confidence 0..1
    det_score: float  # plate detector score 0..1
    box_norm: tuple[float, float, float, float]  # x1, y1, x2, y2 in 0..1 of the full frame
    box_1000: tuple[int, int, int, int]  # x, y, w, h in Protect 0..1000 coords
    candidates: list[tuple[str, float]] = field(default_factory=list)
    crop_jpeg: bytes = b""
    timestamp_ms: int | None = None
    vehicle_tracker_id: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "plate": self.text,
            "confidence": round(self.confidence, 4),
            "detScore": round(self.det_score, 4),
            "coord": list(self.box_1000),
            "candidates": [[t, round(c, 4)] for t, c in self.candidates],
            "timestamp": self.timestamp_ms,
            "vehicleTrackerId": self.vehicle_tracker_id,
        }


@dataclass
class PlateEventResult:
    plates: list[PlateDetection] = field(default_factory=list)
    frames_scanned: int = 0
    detections: int = 0
    infer_ms: int = 0
    pre_process_ms: int = 0
    elapsed_ms: int = 0

    @property
    def best(self) -> PlateDetection | None:
        return max(self.plates, key=lambda p: p.confidence, default=None)

    def to_dict(self) -> dict[str, Any]:
        return {
            "framesScanned": self.frames_scanned,
            "detections": self.detections,
            "plates": [p.to_dict() for p in self.plates],
            "elapsedMs": self.elapsed_ms,
        }


# --------------------------------------------------------------------------------------------
# Model download / verification
# --------------------------------------------------------------------------------------------


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _download(url: str, dest: Path) -> None:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=300) as resp, dest.open("wb") as out:
        while True:
            chunk = resp.read(1 << 20)
            if not chunk:
                break
            out.write(chunk)


def ensure_lpr_model(
    spec: LprModelSpec,
    model_dir: Path,
    *,
    auto_download: bool,
    downloader: Callable[[str, Path], None] | None = None,
) -> Path:
    """Return a SHA-256-verified model path, downloading atomically (``.part`` -> rename)."""
    target = Path(model_dir) / spec.filename
    if target.is_file():
        digest = _sha256_file(target)
        if digest == spec.sha256:
            return target
        LOG.warning("LPR model %s has unexpected SHA-256 %s; re-fetching", target, digest)
        target.unlink()
    if not auto_download:
        raise FileNotFoundError(f"Missing LPR model {target} (lpr.auto_download is false)")
    target.parent.mkdir(parents=True, exist_ok=True)
    part = target.with_name(target.name + ".part")
    LOG.info("Downloading LPR model %s -> %s", spec.url, target)
    try:
        (downloader or _download)(spec.url, part)
        digest = _sha256_file(part)
        if digest != spec.sha256:
            raise RuntimeError(
                f"SHA-256 mismatch for {spec.filename}: got {digest}, expected {spec.sha256}"
            )
        part.replace(target)
    finally:
        part.unlink(missing_ok=True)
    return target


# --------------------------------------------------------------------------------------------
# Geometry helpers
# --------------------------------------------------------------------------------------------


def _norm_box(box: Sequence[float]) -> tuple[float, float, float, float] | None:
    try:
        x1, y1, x2, y2 = (float(v) for v in box)
    except (TypeError, ValueError):
        return None
    if not all(math.isfinite(v) for v in (x1, y1, x2, y2)):
        return None
    x1, x2 = max(0.0, min(x1, x2)), min(1.0, max(x1, x2))
    y1, y2 = max(0.0, min(y1, y2)), min(1.0, max(y1, y2))
    if x2 - x1 <= 0.0 or y2 - y1 <= 0.0:
        return None
    return x1, y1, x2, y2


def _pad_box(box: tuple[float, float, float, float], pad_x: float, pad_y: float) -> tuple[float, float, float, float]:
    x1, y1, x2, y2 = box
    dx = (x2 - x1) * pad_x
    dy = (y2 - y1) * pad_y
    return max(0.0, x1 - dx), max(0.0, y1 - dy), min(1.0, x2 + dx), min(1.0, y2 + dy)


def _box_to_1000(box: tuple[float, float, float, float]) -> tuple[int, int, int, int]:
    x1, y1, x2, y2 = box
    x = min(999, max(0, int(round(x1 * 1000.0))))
    y = min(999, max(0, int(round(y1 * 1000.0))))
    w = max(1, min(1000 - x, int(round((x2 - x1) * 1000.0))))
    h = max(1, min(1000 - y, int(round((y2 - y1) * 1000.0))))
    return x, y, w, h


def _iou(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> float:
    ix = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    inter = ix * iy
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / union if union > 0 else 0.0


def _px_box(box: tuple[float, float, float, float], w: int, h: int) -> tuple[int, int, int, int]:
    x1 = int(math.floor(box[0] * w))
    y1 = int(math.floor(box[1] * h))
    x2 = max(x1 + 1, int(math.ceil(box[2] * w)))
    y2 = max(y1 + 1, int(math.ceil(box[3] * h)))
    return x1, y1, min(w, x2), min(h, y2)


# --------------------------------------------------------------------------------------------
# Recognizer
# --------------------------------------------------------------------------------------------

_VEHICLE_PAD = 0.06
_PLATE_PAD_X = 0.06
_PLATE_PAD_Y = 0.10
_PLATE_NMS_IOU = 0.4
_MAX_PLATES_PER_REGION = 3
_MIN_ASPECT = 0.8  # w/h; motorcycle plates are close to square
_MAX_ASPECT = 6.5
_CROP_JPEG_MAX_SIDE = 320

FrameInput = tuple[int | None, bytes, Sequence[tuple[int, tuple[float, float, float, float]]]]


class LicensePlateRecognizer:
    """Shared plate detector + OCR. One instance serves both the AI Key worker and the AI Port."""

    def __init__(
        self,
        config: LprConfig,
        *,
        acceleration: AccelerationConfig | None = None,
        session_factory: Callable[[Path, int], Any] | None = None,
        downloader: Callable[[str, Path], None] | None = None,
    ) -> None:
        self.config = config
        self.acceleration = acceleration
        self.detector_spec = PLATE_DETECTORS[normalize_detector(getattr(config, "detector", DEFAULT_DETECTOR))]
        self.ocr_spec = PLATE_OCR_MODELS[normalize_ocr_model(getattr(config, "ocr_model", DEFAULT_OCR_MODEL))]
        self.model_dir = Path(config.model_dir) if config.model_dir else Path("./state/models/lpr")
        self._session_factory = session_factory
        self._downloader = downloader
        self._det_session: Any = None
        self._ocr_session: Any = None
        self._det_input = "images"
        self._ocr_input = "input"
        self._grids: np.ndarray | None = None
        self._strides: np.ndarray | None = None
        self._prepare_lock = asyncio.Lock()
        self._infer_sem = asyncio.Semaphore(1)  # bound CPU: one LPR inference at a time
        self.detector_provider: str = "unloaded"
        self.ocr_provider: str = "unloaded"
        self.last_error: str | None = None
        self.frames_scanned = 0
        self.plates_detected = 0
        self.plates_recognized = 0
        self.events_analyzed = 0
        self.last_infer_ms = 0

    # ---------------------------------------------------------------- lifecycle

    @property
    def ready(self) -> bool:
        return self._det_session is not None and self._ocr_session is not None

    def _create_session(self, path: Path, *, label: str = "lpr") -> tuple[Any, str]:
        threads = max(1, int(self.config.threads))
        if self._session_factory is not None:
            sess = self._session_factory(path, threads)
            return sess, session_provider_label(sess)
        return create_onnx_session(
            path,
            threads=threads,
            acceleration=self.acceleration,
            allow_openvino=True,
            label=label,
        )

    def _load_verified(self, spec: LprModelSpec, *, label: str = "lpr") -> tuple[Any, str]:
        path = ensure_lpr_model(
            spec, self.model_dir, auto_download=bool(self.config.auto_download), downloader=self._downloader
        )
        # Re-verify immediately before load so a file swapped after the check is never trusted.
        digest = _sha256_file(path)
        if digest != spec.sha256:
            raise RuntimeError(f"SHA-256 mismatch for {path}: got {digest}, expected {spec.sha256}")
        return self._create_session(path, label=label)

    def _load_sync(self) -> None:
        det, det_provider = self._load_verified(
            self.detector_spec, label=f"lpr:det:{self.detector_spec.key}"
        )
        ocr, ocr_provider = self._load_verified(
            self.ocr_spec, label=f"lpr:ocr:{self.ocr_spec.key}"
        )
        det_inputs = det.get_inputs()
        ocr_inputs = ocr.get_inputs()
        if len(det_inputs) != 1 or len(ocr_inputs) != 1:
            raise RuntimeError("Unexpected LPR model inputs")
        self._det_input = det_inputs[0].name
        self._ocr_input = ocr_inputs[0].name
        if not self.detector_spec.decoded:
            from .aiport_detector import _build_yolox_grids

            self._grids, self._strides = _build_yolox_grids(self.detector_spec.input_size)
        self._det_session = det
        self._ocr_session = ocr
        self.detector_provider = det_provider
        self.ocr_provider = ocr_provider

    async def prepare(self) -> None:
        async with self._prepare_lock:
            if self.ready:
                return
            try:
                await asyncio.to_thread(self._load_sync)
                self.last_error = None
                LOG.info(
                    "License plate recognition ready (detector=%s [%s], ocr=%s [%s], %d threads)",
                    self.detector_spec.key,
                    self.detector_provider,
                    self.ocr_spec.key,
                    self.ocr_provider,
                    max(1, int(self.config.threads)),
                )
            except Exception as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"
                raise

    # ---------------------------------------------------------------- inference

    def _detect_plates_raw(self, rgb: Image.Image) -> list[tuple[tuple[float, float, float, float], float]]:
        """Run the plate detector on an RGB crop; return ((x1,y1,x2,y2) in crop px, score)."""
        size = self.detector_spec.input_size
        w, h = rgb.size
        ratio = min(size / w, size / h)
        nw, nh = max(1, int(round(w * ratio))), max(1, int(round(h * ratio)))
        resized = rgb.resize((nw, nh), Image.Resampling.BILINEAR)
        # Official YOLOX preprocessing: BGR, 0..255 float32, top-left letterbox padded with 114
        canvas = np.full((size, size, 3), 114.0, dtype=np.float32)
        canvas[:nh, :nw, :] = np.asarray(resized, dtype=np.float32)[:, :, ::-1]
        blob = np.ascontiguousarray(canvas.transpose(2, 0, 1)[None, ...])
        raw = np.asarray(self._det_session.run(None, {self._det_input: blob})[0], dtype=np.float32)
        if raw.ndim != 3 or raw.shape[-1] < 6:
            raise RuntimeError(f"Unexpected plate detector output shape {raw.shape}")
        pred = raw[0].copy()
        if not self.detector_spec.decoded:
            assert self._grids is not None and self._strides is not None
            pred[:, :2] = (pred[:, :2] + self._grids[0]) * self._strides[0]
            pred[:, 2:4] = np.exp(np.clip(pred[:, 2:4], -10.0, 10.0)) * self._strides[0]
        scores = pred[:, 4] * pred[:, 5:].max(axis=1)
        keep = np.nonzero(scores >= float(self.config.min_det_score))[0]
        if keep.size == 0:
            return []
        order = keep[np.argsort(-scores[keep])]
        out: list[tuple[tuple[float, float, float, float], float]] = []
        for i in order:
            cx, cy, bw, bh = (float(v) for v in pred[i, :4])
            box = (
                max(0.0, (cx - bw / 2) / ratio),
                max(0.0, (cy - bh / 2) / ratio),
                min(float(w), (cx + bw / 2) / ratio),
                min(float(h), (cy + bh / 2) / ratio),
            )
            if box[2] <= box[0] or box[3] <= box[1]:
                continue
            if any(_iou(box, kept) > _PLATE_NMS_IOU for kept, _ in out):
                continue
            out.append((box, float(scores[i])))
            if len(out) >= _MAX_PLATES_PER_REGION:
                break
        return out

    def _ocr(self, crops: list[Image.Image]) -> list[list[tuple[str, float]]]:
        batch = np.stack(
            [
                np.asarray(c.resize((OCR_IMG_W, OCR_IMG_H), Image.Resampling.BILINEAR), dtype=np.uint8)
                for c in crops
            ]
        )
        outputs = self._ocr_session.run(None, {self._ocr_input: batch})
        probs = np.asarray(outputs[0], dtype=np.float32)
        if probs.ndim != 3 or probs.shape[1:] != (OCR_MAX_SLOTS, len(OCR_ALPHABET)):
            raise RuntimeError(f"Unexpected plate OCR output shape {probs.shape}")
        return [
            decode_plate_slots(
                p,
                min_chars=int(self.config.min_plate_chars),
                max_chars=int(self.config.max_plate_chars),
            )
            for p in probs
        ]

    def detect_plates_in_frame_sync(
        self,
        image_bytes: bytes,
        vehicle_regions: Sequence[tuple[float, float, float, float]] | None = None,
        *,
        timestamp_ms: int | None = None,
        vehicle_tracker_ids: Sequence[int | None] | None = None,
    ) -> list[PlateDetection]:
        """Detect + read plates inside each vehicle region (or the full frame when none)."""
        if not self.ready:
            raise RuntimeError("License plate recognizer is not prepared")
        with Image.open(BytesIO(image_bytes)) as img:
            frame = img.convert("RGB")
        fw, fh = frame.size
        if fw <= 1 or fh <= 1:
            return []
        regions: list[tuple[tuple[float, float, float, float], int | None]] = []
        if vehicle_regions:
            tids = list(vehicle_tracker_ids or [])
            for idx, raw in enumerate(vehicle_regions):
                box = _norm_box(raw)
                if box is not None:
                    regions.append((_pad_box(box, _VEHICLE_PAD, _VEHICLE_PAD), tids[idx] if idx < len(tids) else None))
        else:
            regions.append(((0.0, 0.0, 1.0, 1.0), None))

        found: list[tuple[tuple[float, float, float, float], float, int | None]] = []
        for region, tid in regions:
            rx1, ry1, rx2, ry2 = _px_box(region, fw, fh)
            if rx2 - rx1 < 16 or ry2 - ry1 < 16:
                continue
            crop = frame.crop((rx1, ry1, rx2, ry2))
            for (bx1, by1, bx2, by2), score in self._detect_plates_raw(crop):
                box_px = (rx1 + bx1, ry1 + by1, rx1 + bx2, ry1 + by2)
                pw, ph = box_px[2] - box_px[0], box_px[3] - box_px[1]
                if min(pw, ph) < int(self.config.min_plate_px) or not _MIN_ASPECT <= pw / ph <= _MAX_ASPECT:
                    continue
                norm = (box_px[0] / fw, box_px[1] / fh, box_px[2] / fw, box_px[3] / fh)
                dup = next((i for i, f in enumerate(found) if _iou(f[0], norm) > _PLATE_NMS_IOU), None)
                if dup is not None:
                    if score > found[dup][1]:
                        found[dup] = (norm, score, found[dup][2] if found[dup][2] is not None else tid)
                    continue
                found.append((norm, score, tid))
        self.frames_scanned += 1
        if not found:
            return []
        self.plates_detected += len(found)

        crops: list[Image.Image] = []
        for norm, _score, _tid in found:
            padded = _pad_box(norm, _PLATE_PAD_X, _PLATE_PAD_Y)
            crops.append(frame.crop(_px_box(padded, fw, fh)))
        reads = self._ocr(crops)

        out: list[PlateDetection] = []
        for (norm, score, tid), crop, cands in zip(found, crops, reads, strict=True):
            if not cands or cands[0][1] < float(self.config.min_ocr_confidence):
                continue
            thumb = crop.copy()
            thumb.thumbnail((_CROP_JPEG_MAX_SIDE, _CROP_JPEG_MAX_SIDE))
            buf = BytesIO()
            thumb.save(buf, format="JPEG", quality=90)
            out.append(
                PlateDetection(
                    text=cands[0][0],
                    confidence=cands[0][1],
                    det_score=score,
                    box_norm=norm,
                    box_1000=_box_to_1000(norm),
                    candidates=cands,
                    crop_jpeg=buf.getvalue(),
                    timestamp_ms=timestamp_ms,
                    vehicle_tracker_id=tid,
                )
            )
        self.plates_recognized += len(out)
        return out

    async def _ensure_ready(self) -> None:
        if not self.ready:
            await self.prepare()

    async def detect_plates_in_frame(
        self,
        image_bytes: bytes,
        vehicle_regions: Sequence[tuple[float, float, float, float]] | None = None,
        *,
        timestamp_ms: int | None = None,
        vehicle_tracker_ids: Sequence[int | None] | None = None,
    ) -> list[PlateDetection]:
        await self._ensure_ready()
        async with self._infer_sem:
            started = time.monotonic()
            try:
                return await asyncio.to_thread(
                    self.detect_plates_in_frame_sync,
                    image_bytes,
                    vehicle_regions,
                    timestamp_ms=timestamp_ms,
                    vehicle_tracker_ids=vehicle_tracker_ids,
                )
            finally:
                self.last_infer_ms = round((time.monotonic() - started) * 1000)

    def analyze_frames_sync(self, frames: Sequence[FrameInput]) -> PlateEventResult:
        """Scan ``(ts, jpeg, [(vehicle_tracker_id, (x1,y1,x2,y2)), ...])`` frames; vote per vehicle.

        Reads are grouped per vehicle tracker (or per text when no tracker is known). Within a
        group the text with the highest summed confidence wins; its most confident instance
        provides the crop/box. A vehicle with a locked read (>= ``LPR_LOCK_CONFIDENCE``) is not
        re-scanned in later frames.
        """
        started = time.monotonic()
        result = PlateEventResult()
        votes: dict[Any, dict[str, list[PlateDetection]]] = {}
        locked: set[int] = set()
        for ts, data, regions in list(frames)[: max(1, int(self.config.max_frames))]:
            todo = [(tid, box) for tid, box in regions if tid not in locked]
            if regions and not todo:
                continue
            try:
                dets = self.detect_plates_in_frame_sync(
                    data,
                    [box for _tid, box in todo] or None,
                    timestamp_ms=ts,
                    vehicle_tracker_ids=[tid for tid, _box in todo],
                )
            except Exception as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"
                LOG.debug("LPR frame failed: %s", exc)
                continue
            result.frames_scanned += 1
            result.detections += len(dets)
            for det in dets:
                group = det.vehicle_tracker_id if det.vehicle_tracker_id is not None else f"text:{det.text}"
                votes.setdefault(group, {}).setdefault(det.text, []).append(det)
                if det.vehicle_tracker_id is not None and det.confidence >= LPR_LOCK_CONFIDENCE:
                    locked.add(det.vehicle_tracker_id)

        for by_text in votes.values():
            text, dets = max(by_text.items(), key=lambda kv: (sum(d.confidence for d in kv[1]), len(kv[1])))
            best = max(dets, key=lambda d: d.confidence)
            # Merge alternates seen across frames into the winner's top-K list.
            cand: dict[str, float] = {}
            for alt_dets in by_text.values():
                for d in alt_dets:
                    for t, c in d.candidates:
                        cand[t] = max(cand.get(t, 0.0), c)
            cand[text] = max(cand.get(text, 0.0), best.confidence)
            ranked = sorted(cand.items(), key=lambda kv: (kv[0] != text, -kv[1]))[:LPR_TOP_K]
            best.candidates = [(t, float(c)) for t, c in ranked]
            result.plates.append(best)
        result.plates.sort(key=lambda d: -d.confidence)
        result.elapsed_ms = round((time.monotonic() - started) * 1000)
        result.infer_ms = result.elapsed_ms
        self.events_analyzed += 1
        return result

    async def analyze_frames(self, frames: Sequence[FrameInput]) -> PlateEventResult:
        await self._ensure_ready()
        async with self._infer_sem:
            return await asyncio.to_thread(self.analyze_frames_sync, frames)

    def status(self) -> dict[str, Any]:
        return {
            "enabled": True,
            "ready": self.ready,
            "nativeProtect": bool(self.config.native_protect),
            "detector": f"{self.detector_spec.key} ({self.detector_spec.source}, {self.detector_spec.license})",
            "ocr": f"{self.ocr_spec.key} ({self.ocr_spec.source}, {self.ocr_spec.license})",
            "detectorProvider": self.detector_provider,
            "ocrProvider": self.ocr_provider,
            "framesScanned": self.frames_scanned,
            "platesDetected": self.plates_detected,
            "platesRecognized": self.plates_recognized,
            "eventsAnalyzed": self.events_analyzed,
            "lastInferMs": self.last_infer_ms,
            "lastError": self.last_error,
        }


# --------------------------------------------------------------------------------------------
# Protect 7.4.112 ``lpr`` multipart part (lprInferenceSchema / saveLicensePlateRecognition)
# --------------------------------------------------------------------------------------------

_PROTECT_COLORS = {
    "black": "black", "white": "white", "gray": "gray", "grey": "gray", "silver": "gray",
    "red": "red", "maroon": "red", "blue": "blue", "navy": "blue", "green": "green",
    "yellow": "yellow", "gold": "yellow", "orange": "orange", "brown": "brown", "beige": "brown",
    "tan": "brown", "purple": "purple", "pink": "pink",
}  # fmt: skip
_PROTECT_VEHICLE_TYPES = {
    "car": "car", "sedan": "car", "suv": "car", "coupe": "car", "hatchback": "car",
    "wagon": "car", "convertible": "car", "crossover": "car", "truck": "truck",
    "pickup": "truck", "pickup truck": "truck", "van": "van", "minivan": "van",
    "motorcycle": "motorcycle", "motorbike": "motorcycle", "scooter": "motorcycle", "bus": "bus",
}  # fmt: skip


def vehicle_attrs_from_vlm(attributes: dict[str, Any] | None) -> dict[str, Any]:
    """Map VLM ``vehicle_color`` / ``vehicle_type`` onto Protect ``color`` / ``vehicleType``."""
    out: dict[str, Any] = {}
    if not attributes:
        return out
    color = str(attributes.get("vehicle_color") or "").strip().lower()
    if color in _PROTECT_COLORS:
        out["color"] = {"val": _PROTECT_COLORS[color], "confidence": 75}
    vtype = str(attributes.get("vehicle_type") or "").strip().lower()
    if vtype in _PROTECT_VEHICLE_TYPES:
        out["vehicleType"] = {"val": _PROTECT_VEHICLE_TYPES[vtype], "confidence": 75}
    return out


def build_lpr_inference_payload(
    camera_id: str,
    event_id: str,
    plates: Sequence[PlateDetection],
    *,
    infer_ms: int = 0,
    pre_process_ms: int = 0,
    elapsed_ms: int | None = None,
    vehicle_attrs: dict[int, dict[str, Any]] | None = None,
    now_ms: int | None = None,
    tracker_id_base: int = LPR_TRACKER_ID_BASE,
) -> tuple[dict[str, Any], list[tuple[str, bytes]]]:
    """Build the ``lpr`` JSON part + ``[(str(plate_tid), jpeg)]`` multipart image parts.

    ``lprAttrs`` carries both the existing vehicle tracker (``objectType: "vehicle"``, so
    Protect attaches ``matchedName`` to the vehicle smartDetectObject and ``VehicleRecognizer``
    joins the ``vehicle_LPR-<PLATE>`` group) and the 920_000+ plate snapshot tracker
    (``objectType: "licensePlate"``, which creates the licensePlate smartDetectObject).
    """
    wall_now = int(now_ms if now_ms is not None else time.time() * 1000)
    event_tracks: list[dict[str, Any]] = []
    lpr_attrs: dict[str, dict[str, Any]] = {}
    snapshots: list[dict[str, Any]] = []
    images: list[tuple[str, bytes]] = []
    for idx, plate in enumerate(p for p in plates if p.text and p.crop_jpeg):
        tid = tracker_id_base + idx + 1
        ts = int(plate.timestamp_ms) if plate.timestamp_ms is not None else wall_now
        candidates = plate.candidates or [(plate.text, plate.confidence)]
        event_tracks.append(
            {
                "timestamp": ts,
                "descriptors": [
                    {
                        "attributes": {},
                        "boxColor": "#ffffff",
                        "confidenceLevel": max(0, min(100, int(round(plate.confidence * 100)))),
                        "coord": [int(v) for v in plate.box_1000],
                        "coord3d": [0, 0, 0],
                        "lines": [],
                        "name": plate.text,
                        "objectType": "licensePlate",
                        "stationary": False,
                        "tag": "",
                        "trackerID": tid,
                        "zones": [],
                    }
                ],
            }
        )
        if plate.vehicle_tracker_id is not None:
            vid = str(int(plate.vehicle_tracker_id))
            prev = lpr_attrs.get(vid)
            if prev is None or float(prev["topKCandidate"][0]["confidence"]) < plate.confidence:
                lpr_attrs[vid] = plate_recognition_attrs(
                    "vehicle",
                    plate.text,
                    candidates,
                    extra=(vehicle_attrs or {}).get(int(plate.vehicle_tracker_id)),
                )
        lpr_attrs[str(tid)] = plate_recognition_attrs("licensePlate", plate.text, candidates)
        snapshots.append(
            {
                "clockBestMonotonic": ts,
                "clockBestWall": ts,
                "smartDetectHeatmap": "",
                "smartDetectSnapshot": f"{tid}.jpg",
                "smartDetectSnapshotName": plate.text,
                "smartDetectSnapshotType": "licensePlate",
                "trackerID": tid,
            }
        )
        images.append((str(tid), plate.crop_jpeg))
    total = int(elapsed_ms if elapsed_ms is not None else infer_ms + pre_process_ms)
    payload: dict[str, Any] = {
        "cameraId": str(camera_id),
        "eventId": str(event_id),
        "eventTracks": event_tracks,
        "lprAttrs": lpr_attrs,
        "lprSnapshots": snapshots,
        "inferMs": int(infer_ms),
        "preProcessMs": int(pre_process_ms),
        "status": "ok",
        "timeElapsedMs": total,
    }
    return payload, images
