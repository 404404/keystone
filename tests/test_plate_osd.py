import asyncio
import io
import shutil
import subprocess
from pathlib import Path

import pytest
from PIL import Image, ImageDraw, ImageFont

from keystone.plate_osd import OsdConfig, OsdRead, OsdWorker, TesseractOsdProvider, normalize_plate


@pytest.mark.parametrize(("raw", "expected"), [
    ("粤Ａ·１２３４５", ("粤A12345", "CN")),
    ("粤Z 1234 港", ("粤Z1234港", "CN-cross-border")),
    ("AB-1234", ("AB1234", "HK")),
    ("MZ-12-34", ("MZ1234", "HK/MO")),
    ("O0I1", ("O0I1", "unknown")),
])
def test_normalization_does_not_guess(raw, expected):
    assert normalize_plate(raw) == expected


def test_regions_and_limits():
    assert normalize_plate("MZ-12-34", "MO") == ("MZ1234", "MO")
    cfg = OsdConfig.parse({"enabled": True, "regions": [[0, 0, 0.5, 0.2], [0, 0.2, 0.5, 0.4]]})
    assert len(cfg.regions) == 2
    with pytest.raises(ValueError):
        OsdConfig.parse({"regions": [[0.5, 0, 0.1, 1]]})
    with pytest.raises(ValueError):
        OsdConfig.parse({"max_samples": 1, "confirmation_count": 2})


@pytest.mark.asyncio
async def test_shadow_worker_fences_and_confirms_separate_regions():
    class Reader:
        async def read(self, image, cfg):
            assert image.startswith(b"frame")
            return [OsdRead("AB1234", "AB1234", "HK", .9, 0),
                    OsdRead("CD5678", "CD5678", "HK", .9, 1)]

    worker = OsdWorker(Reader())
    cfg = OsdConfig(enabled=True, regions=((0, 0, 1, 1),), initial_delay=0,
                    interval=0, max_samples=2, confirmation_count=2)
    frames = iter([b"frame1", b"frame2"])
    async def image():
        return next(frames)
    worker.trigger("cam", cfg, image, lambda: True)
    task = worker.tasks["cam"]
    await task
    await asyncio.sleep(0)
    assert {r.normalized for _, r in worker.observations["cam"]} == {"AB1234", "CD5678"}
    assert worker.stats["cam"]["confirmed"] == 2
    worker.trigger("other", cfg, image, lambda: False)
    await worker.tasks["other"]
    assert not worker.observations.get("other")


@pytest.mark.asyncio
async def test_hybrid_vehicle_entry_is_independent_of_periodic_cooldown():
    worker = OsdWorker()
    cfg = OsdConfig(enabled=True, mode="hybrid", regions=((0, 0, 1, 1),),
                    initial_delay=0, max_samples=1, confirmation_count=1)

    async def image():
        return None

    worker.trigger("cam", cfg, image, lambda: True, kind="periodic")
    await worker.tasks["cam"]
    await asyncio.sleep(0)
    assert worker.vehicle_state("cam", True, cancel_on_leave=False)
    worker.trigger("cam", cfg, image, lambda: True, kind="vehicle")
    await worker.tasks["cam"]
    await asyncio.sleep(0)
    assert worker.stats["cam"]["requests"] == 2
    assert not worker.vehicle_state("cam", True, cancel_on_leave=False)
    worker.vehicle_state("cam", False, cancel_on_leave=False)
    worker.vehicle_state("cam", False, cancel_on_leave=False)
    assert worker.vehicle_state("cam", True, cancel_on_leave=False)
    worker.trigger("cam", cfg, image, lambda: True, kind="vehicle")
    assert worker.stats["cam"]["requests"] == 2
    await worker.stop("cam")
    assert not worker.last and not worker.vehicle_present


@pytest.mark.asyncio
@pytest.mark.skipif(not shutil.which("tesseract"), reason="local Tesseract executable unavailable")
async def test_real_tesseract_english_osd():
    image = Image.new("RGB", (480, 100), "white")
    font = ImageFont.truetype("DejaVuSans.ttf", 56)
    ImageDraw.Draw(image).text((15, 8), "AB1234", fill="black", font=font)
    data = io.BytesIO()
    image.save(data, "PNG")
    cfg = OsdConfig.parse({"regions": [[0, 0, 1, 1]]})
    provider = TesseractOsdProvider(languages="eng")
    reads = await provider.read(data.getvalue(), cfg)
    assert any(r.normalized == "AB1234" for r in reads)
    observations = await provider.observe(data.getvalue(), camera_id="cam", profile_identity="p",
                                          timestamp_ms=1, config=cfg)
    assert observations[0].physical_box_norm is None
    assert observations[0].source == "camera_osd"


@pytest.mark.asyncio
async def test_real_tesseract_chinese_osd():
    font_path = Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc")
    if not shutil.which("tesseract") or not font_path.is_file():
        pytest.skip("local Tesseract and Noto CJK font unavailable")
    languages = subprocess.run(["tesseract", "--list-langs"], capture_output=True, text=True, check=True).stdout
    if "chi_sim" not in languages.splitlines():
        pytest.skip("Tesseract chi_sim language data unavailable")
    image = Image.new("RGB", (520, 120), "white")
    ImageDraw.Draw(image).text((15, 8), "粤A12345", fill="black", font=ImageFont.truetype(str(font_path), 70))
    data = io.BytesIO()
    image.save(data, "PNG")
    provider = TesseractOsdProvider(languages="chi_sim+eng")
    reads = await provider.read(data.getvalue(), OsdConfig.parse({"regions": [[0, 0, 1, 1]]}))
    assert any(read.normalized == "粤A12345" and read.confidence >= 0.65 for read in reads)
