"""Exercise the pinned D-FINE model on CPU in an isolated qualification container."""

import io
import sys
import tempfile
from pathlib import Path

from PIL import Image

from keystone.aiport_package import DFinePackageDetector
from keystone.config import AccelerationConfig


def main() -> None:
    if len(sys.argv) not in (2, 3) or sys.argv[1] not in {"cpu", "intel"}:
        raise SystemExit("Expected cpu or intel, optionally followed by a local model directory")
    with tempfile.TemporaryDirectory() as directory:
        detector = DFinePackageDetector(
            model_dir=Path(sys.argv[2]) if len(sys.argv) == 3 else Path(directory),
            quantization="int8",
            auto_download=len(sys.argv) == 2,
            threads=1,
            acceleration=AccelerationConfig(provider="cpu"),
        )
        detector._load_sync()
        frame = io.BytesIO()
        Image.new("RGB", (640, 360), (80, 90, 100)).save(frame, format="JPEG")
        detector.detect_raw_sync(frame.getvalue())
        assert detector._session.provider == "CPUExecutionProvider"
        print(f"DFINE_INT8_CPU_INFERENCE_OK variant={sys.argv[1]}")


if __name__ == "__main__":
    main()
