"""Opt-in, local camera OSD OCR. Observations stay in shadow mode."""
from __future__ import annotations

import asyncio
import contextlib
import csv
import hashlib
import io
import math
import re
import shutil
import time
import unicodedata
from collections import Counter, deque
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass

from PIL import Image, ImageEnhance

from .lpr import PlateObservation

Region = tuple[float, float, float, float]
_PROVINCES = "京津沪渝冀豫云辽黑湘皖鲁新苏浙赣鄂桂甘晋蒙陕吉闽贵粤青藏川宁琼"
_MAINLAND = re.compile(rf"^[{_PROVINCES}][A-Z][A-Z0-9]{{5,6}}$")
_CROSS = re.compile(r"^粤Z[A-Z0-9]{4}[港澳]$")
_HK = re.compile(r"^[A-Z]{1,2}[0-9]{1,4}$")
_MO = re.compile(r"^M[A-Z][0-9]{4}$")


def normalize_plate(raw: str, region_hint: str = "auto") -> tuple[str, str]:
    """Normalize typography without guessing visually similar characters."""
    text = unicodedata.normalize("NFKC", raw).upper()
    text = re.sub(r"[\s·•.\-]", "", text)
    if _CROSS.fullmatch(text):
        region = "CN-cross-border"
    elif _MAINLAND.fullmatch(text):
        region = "CN"
    elif _MO.fullmatch(text) and _HK.fullmatch(text):
        region = region_hint if region_hint in {"HK", "MO"} else "HK/MO"
    elif _MO.fullmatch(text):
        region = "MO"
    elif _HK.fullmatch(text):
        region = "HK"
    else:
        region = "unknown"
    return text, region


@dataclass(frozen=True)
class OsdConfig:
    enabled: bool = False
    mode: str = "vehicle_triggered"
    source: str = "main"
    region_hint: str = "auto"
    regions: tuple[Region, ...] = ()
    initial_delay: float = 1.0
    interval: float = 1.0
    max_samples: int = 5
    confirmation_count: int = 2
    cooldown: float = 15.0
    timeout: float = 5.0
    min_confidence: float = 0.65
    shadow: bool = True

    @classmethod
    def parse(cls, value: Mapping[str, object]) -> OsdConfig:
        regions = tuple(tuple(float(n) for n in r) for r in value.get("regions", ()))
        if len(regions) > 8 or any(
            len(r) != 4 or not all(math.isfinite(n) for n in r)
            or not 0 <= r[0] < r[2] <= 1 or not 0 <= r[1] < r[3] <= 1
            for r in regions
        ):
            raise ValueError("OSD regions must be normalized rectangles")
        cfg = cls(
            enabled=value.get("enabled") is True, mode=str(value.get("mode", "vehicle_triggered")),
            source=str(value.get("source", "main")), region_hint=str(value.get("region_hint", "auto")), regions=regions,
            initial_delay=float(value.get("initial_delay", 1)),
            interval=float(value.get("interval", 1)), max_samples=int(value.get("max_samples", 5)),
            confirmation_count=int(value.get("confirmation_count", 2)),
            cooldown=float(value.get("cooldown", 15)), timeout=float(value.get("timeout", 5)),
            min_confidence=float(value.get("min_confidence", 0.65)),
        )
        if (cfg.mode not in {"disabled", "vehicle_triggered", "periodic", "hybrid"}
            or cfg.source not in {"main", "analysis"} or cfg.region_hint not in {"auto", "CN", "HK", "MO"}
            or not 0 <= cfg.initial_delay <= 30
            or not 0.2 <= cfg.interval <= 60 or not 1 <= cfg.max_samples <= 20
            or not 1 <= cfg.confirmation_count <= cfg.max_samples or not 1 <= cfg.cooldown <= 3600
            or not 0.5 <= cfg.timeout <= 30 or not 0 <= cfg.min_confidence <= 1):
            raise ValueError("Invalid OSD OCR settings")
        return cfg


@dataclass(frozen=True)
class OsdRead:
    raw: str
    normalized: str
    region: str
    confidence: float
    roi: int
    confirmed: bool = False
    profile_identity: str | None = None
    generation: int | None = None


class TesseractOsdProvider:
    """Local Tesseract CLI; never downloads language data or exposes physical boxes."""
    provider_id = "camera_osd"

    def __init__(self, binary: str = "tesseract", languages: str = "chi_sim+chi_tra+eng") -> None:
        self.binary = binary
        self.languages = languages
        self.languages_available: bool | None = None
        self._language_check = asyncio.Lock()

    @property
    def ready(self) -> bool:
        return shutil.which(self.binary) is not None

    async def _check_languages(self) -> None:
        async with self._language_check:
            if self.languages_available is not None:
                return
            proc = await asyncio.create_subprocess_exec(
                self.binary, "--list-langs", stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                async with asyncio.timeout(3):
                    output, _ = await proc.communicate()
                languages = set(output.decode("utf-8", "replace").splitlines())
                self.languages_available = proc.returncode == 0 and set(self.languages.split("+")) <= languages
            finally:
                if proc.returncode is None:
                    with contextlib.suppress(ProcessLookupError):
                        proc.kill()
                    await proc.wait()

    @staticmethod
    def _crops(image: bytes, cfg: OsdConfig) -> list[bytes]:
        with Image.open(io.BytesIO(image)) as src:
            src.load()
            width, height = src.size
            crops = []
            for r in cfg.regions:
                crop = src.crop(tuple(round(n * s) for n, s in zip(r, (width, height, width, height), strict=True)))
                crop = ImageEnhance.Contrast(crop.convert("L")).enhance(1.5)
                crop.thumbnail((2048, 1024))
                if crop.height < 64:
                    crop = crop.resize((max(1, round(crop.width * 64 / crop.height)), 64))
                out = io.BytesIO()
                crop.save(out, format="PNG")
                crops.append(out.getvalue())
        return crops

    async def read(self, image: bytes, cfg: OsdConfig) -> list[OsdRead]:
        if not self.ready:
            raise RuntimeError("tesseract_missing")
        await self._check_languages()
        if not self.languages_available:
            raise RuntimeError("language_missing")
        crops = await asyncio.to_thread(self._crops, image, cfg)
        result = []
        available = self.languages.split("+")
        preferred = ["chi_tra", "chi_sim", "eng"] if cfg.region_hint in {"HK", "MO"} else ["chi_sim", "chi_tra", "eng"]
        languages = [lang for lang in preferred if lang in available]
        if not languages:
            languages = [self.languages]
        for index, crop in enumerate(crops):
            # Tesseract's combined CJK/Latin model can read a Chinese province
            # character as Latin letters. Try individual installed models in order.
            reads = []
            for language in languages:
                reads = await self._read_crop(crop, index, cfg, language)
                if any(r.region != "unknown" and r.confidence >= cfg.min_confidence for r in reads):
                    break
            result.extend(reads)
        return result

    async def _read_crop(self, crop: bytes, index: int, cfg: OsdConfig, language: str) -> list[OsdRead]:
        proc = await asyncio.create_subprocess_exec(
            self.binary, "stdin", "stdout", "-l", language, "--psm", "6", "tsv",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            async with asyncio.timeout(cfg.timeout):
                output, _ = await proc.communicate(crop)
            if proc.returncode:
                raise RuntimeError("tesseract_failed")
        finally:
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                await proc.wait()
        result = []
        rows = csv.DictReader(io.StringIO(output.decode("utf-8", "replace")), delimiter="\t")
        lines: dict[tuple[str, str, str], list[tuple[str, float]]] = {}
        for row in rows:
            try:
                confidence = float(row["conf"]) / 100
                if row["text"].strip() and confidence >= 0:
                    key = (row["block_num"], row["par_num"], row["line_num"])
                    lines.setdefault(key, []).append((row["text"].strip(), confidence))
            except (KeyError, ValueError):
                continue
        for words in lines.values():
            raw = " ".join(word for word, _ in words)
            normalized, region = normalize_plate(raw, cfg.region_hint)
            # Tesseract often emits a low-confidence single CJK token beside
            # a longer, confident Latin/digit token. Weight by character count.
            confidence = sum(len(word) * c for word, c in words) / sum(len(word) for word, _ in words)
            result.append(OsdRead(raw, normalized, region, confidence, index))
        return result

    async def observe(
        self, image_bytes: bytes, *, camera_id: str, profile_identity: str, timestamp_ms: int,
        vehicle_regions=None, vehicle_tracker_ids=None, config: OsdConfig | None = None,
    ) -> list[PlateObservation]:
        # OSD regions are text regions, never physical plate boxes or vehicle identities.
        if config is None:
            return []
        return [
            PlateObservation(camera_id, profile_identity, item.normalized, item.confidence,
                             timestamp_ms, "camera_osd", dedupe_key=f"{item.roi}:{item.normalized}")
            for item in await self.read(image_bytes, config)
            if item.region != "unknown" and item.confidence >= config.min_confidence
        ]


class OsdWorker:
    """One cancellable task per camera, bounded shadow history and global concurrency."""
    def __init__(self, provider: TesseractOsdProvider | None = None) -> None:
        self.provider = provider or TesseractOsdProvider()
        self.slots = asyncio.Semaphore(1)
        self.tasks: dict[str, asyncio.Task[None]] = {}
        self.last: dict[tuple[str, str], float] = {}
        self.stats: dict[str, Counter[str]] = {}
        self.observations: dict[str, deque[tuple[int, OsdRead]]] = {}
        self.absent: dict[str, int] = {}
        self.vehicle_present: set[str] = set()
        self.durations: dict[str, deque[float]] = {}

    def status(self, camera: str, raw: object) -> dict:
        try:
            cfg = OsdConfig.parse(raw) if isinstance(raw, Mapping) else OsdConfig()
        except (TypeError, ValueError):
            return {"enabled": False, "provider": "tesseract", "state": "invalid_config"}
        durations = sorted(self.durations.get(camera, ()))

        def percentile(fraction: float) -> float | None:
            return round(durations[round((len(durations) - 1) * fraction)], 1) if durations else None

        return {
            "enabled": cfg.enabled and cfg.mode != "disabled",
            "provider": "tesseract", "mode": cfg.mode, "regions": len(cfg.regions),
            "shadow": True, "binaryAvailable": self.provider.ready,
            "languagesAvailable": self.provider.languages_available,
            "state": "running" if camera in self.tasks else "idle",
            "stats": dict(self.stats.get(camera, {})),
            "p50Ms": percentile(.5), "p95Ms": percentile(.95), "p99Ms": percentile(.99),
        }

    def trigger(self, camera: str, cfg: OsdConfig, image: Callable[[], Awaitable[bytes | None]],
                current: Callable[[], bool], *, profile_identity: str = "", generation: int = 0,
                kind: str = "vehicle") -> None:
        if not cfg.enabled or cfg.mode == "disabled" or not cfg.regions:
            return
        now = time.monotonic()
        key = (camera, kind)
        if camera in self.tasks or now - self.last.get(key, -math.inf) < cfg.cooldown:
            return
        self.last[key] = now
        self.stats.setdefault(camera, Counter())["requests"] += 1
        task = asyncio.create_task(self._run(camera, cfg, image, current, profile_identity, generation))
        self.tasks[camera] = task
        task.add_done_callback(lambda done: self._done(camera, done))

    def _done(self, camera: str, task: asyncio.Task[None]) -> None:
        if self.tasks.get(camera) is task:
            self.tasks.pop(camera, None)
        if not task.cancelled():
            task.exception()

    async def _run(self, camera: str, cfg: OsdConfig, image: Callable[[], Awaitable[bytes | None]],
                   current: Callable[[], bool], profile_identity: str, generation: int) -> None:
        stats = self.stats[camera]
        votes: Counter[tuple[int, str]] = Counter()
        seen: set[bytes] = set()
        try:
            await asyncio.sleep(cfg.initial_delay)
            for sample in range(cfg.max_samples):
                if not current():
                    stats["cancelled"] += 1
                    return
                reads = []
                async with asyncio.timeout(cfg.timeout):
                    async with self.slots:
                        frame = await image()
                        digest = hashlib.sha256(frame).digest() if frame else None
                        if digest is None:
                            stats["no_frame"] += 1
                        elif digest in seen:
                            stats["duplicate_frame"] += 1
                        else:
                            seen.add(digest)
                            started = time.monotonic()
                            stats["attempts"] += 1
                            reads = await self.provider.read(frame, cfg)
                            self.durations.setdefault(camera, deque(maxlen=128)).append(
                                (time.monotonic() - started) * 1000
                            )
                            if reads:
                                stats["success"] += 1
                if not current():
                    stats["expired"] += 1
                    return
                for read in reads:
                    if read.confidence < cfg.min_confidence or read.region == "unknown":
                        stats["low_confidence_or_format"] += 1
                        continue
                    key = (read.roi, read.normalized)
                    votes[key] += 1
                    if votes[key] == cfg.confirmation_count:
                        from dataclasses import replace
                        confirmed = replace(read, confirmed=True, profile_identity=profile_identity,
                                            generation=generation)
                        self.observations.setdefault(camera, deque(maxlen=32)).append(
                            (int(time.time() * 1000), confirmed)
                        )
                        stats["confirmed"] += 1
                if sample + 1 < cfg.max_samples:
                    await asyncio.sleep(cfg.interval)
        except TimeoutError:
            stats["timeout"] += 1
        except RuntimeError as exc:
            if str(exc) in {"tesseract_missing", "language_missing", "tesseract_failed"}:
                stats[str(exc)] += 1
            stats["failed"] += 1
        except (OSError, ValueError):
            stats["failed"] += 1

    def vehicle_state(self, camera: str, present: bool, *, cancel_on_leave: bool = True) -> bool:
        if present:
            self.absent.pop(camera, None)
            entering = camera not in self.vehicle_present
            self.vehicle_present.add(camera)
            return entering
        self.absent[camera] = min(2, self.absent.get(camera, 0) + 1)
        if self.absent[camera] >= 2:
            self.vehicle_present.discard(camera)
            if cancel_on_leave and (task := self.tasks.get(camera)):
                task.cancel()
        return False

    async def stop(self, camera: str) -> None:
        self.absent.pop(camera, None)
        self.vehicle_present.discard(camera)
        self.observations.pop(camera, None)
        for key in [key for key in self.last if key[0] == camera]:
            self.last.pop(key, None)
        task = self.tasks.get(camera)
        if task:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
