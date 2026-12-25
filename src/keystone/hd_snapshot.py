"""Bounded, best effort event snapshot enhancement from an existing relay."""
from __future__ import annotations

import asyncio
import contextlib
import time
from collections import Counter
from collections.abc import Callable
from io import BytesIO

from PIL import Image, ImageDraw

from .aiport_detector import crop_detection_jpeg
from .aiport_flv import FlvStreamRelay, terminate_process


class HdSnapshots:
    def __init__(self, ffmpeg: str) -> None:
        self.ffmpeg = ffmpeg
        self.slot = asyncio.Semaphore(1)
        self.tasks: dict[str, asyncio.Task[None]] = {}
        self.pending_names: dict[str, frozenset[str]] = {}
        self.stats: dict[str, Counter[str]] = {}

    def request(self, camera: str, relay: FlvStreamRelay, payload: dict, cache,
                current: Callable[[], bool], tolerance: int, boxes: bool = False) -> None:
        name = payload.get("smartDetectSnapshotFullFoV")
        entries = payload.get("smartDetectSnapshots") or []
        if not isinstance(name, str) or not name or not isinstance(entries, list) or not entries:
            return
        stats = self.stats.setdefault(camera, Counter())
        stats["requests"] += 1
        if camera in self.tasks:
            stats["busy_fallback"] += 1
            stats["fallback"] += 1
            return
        self.pending_names[camera] = frozenset(
            [name] + [entry["smartDetectSnapshot"] for entry in entries[:4]
                      if isinstance(entry, dict) and isinstance(entry.get("smartDetectSnapshot"), str)]
        )
        task = asyncio.create_task(self._run(camera, relay, name, entries[:4], cache, current, tolerance, boxes))
        self.tasks[camera] = task
        def done(finished: asyncio.Task[None]) -> None:
            if self.tasks.get(camera) is finished:
                self.tasks.pop(camera, None)
                self.pending_names.pop(camera, None)
            if not finished.cancelled():
                finished.exception()
        task.add_done_callback(done)

    async def wait_for(self, name: str, camera: str = "") -> None:
        """Give an already running enhancement a short chance before snapshot upload."""
        matches = [key for key, names in self.pending_names.items()
                   if name in names and (not camera or key == camera)]
        if len(matches) != 1 or (task := self.tasks.get(matches[0])) is None:
            return
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=0.75)
        except TimeoutError:
            pass  # The original analysis image remains available.
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
        except Exception:
            pass  # Enhancement failures must not prevent the original upload.

    async def _run(self, camera: str, relay: FlvStreamRelay, name: str, entries: list,
                   cache, current: Callable[[], bool], tolerance: int, boxes: bool) -> None:
        stats = self.stats[camera]
        matched_any = False
        try:
            async with asyncio.timeout(5):
                async with self.slot:
                    for index, entry in enumerate(entries):
                        if not current() or not isinstance(entry, dict):
                            return
                        stamp = entry.get("clockBestWall")
                        matched = relay.snapshot_gop_at(stamp, tolerance) if isinstance(stamp, int) else None
                        if not matched:
                            stats["no_timed_gop"] += 1
                            continue
                        data, offset, error = matched
                        started = time.monotonic()
                        proc = await asyncio.create_subprocess_exec(
                            self.ffmpeg, "-nostdin", "-loglevel", "error", "-f", "flv", "-i", "pipe:0",
                            "-ss", str(offset / 1000), "-map", "0:v:0", "-frames:v", "1",
                            "-q:v", "2", "-f", "image2pipe", "-vcodec", "mjpeg", "pipe:1",
                            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                            stderr=asyncio.subprocess.DEVNULL,
                        )
                        try:
                            jpeg, _ = await proc.communicate(data)
                        finally:
                            await terminate_process(proc)
                        elapsed_ms = round((time.monotonic() - started) * 1000)
                        stats["last_decode_ms"] = elapsed_ms
                        stats["max_decode_ms"] = max(stats["max_decode_ms"], elapsed_ms)
                        if not jpeg.startswith(b"\xff\xd8") or not current():
                            stats["decode_failed"] += 1
                            continue
                        bounds = entry.get("boundingBox")
                        if not isinstance(bounds, list) or len(bounds) != 4:
                            continue
                        x, y, w, h = (float(v) / 1000 for v in bounds)
                        if not 0 <= x < x + w <= 1 or not 0 <= y < y + h <= 1:
                            continue
                        crop_name = entry.get("smartDetectSnapshot")
                        if isinstance(crop_name, str) and cache.get(crop_name) is not None:
                            crop, _, _ = await asyncio.to_thread(
                                crop_detection_jpeg, jpeg, (x, y, x + w, y + h)
                            )
                            if not current():
                                return
                            cache.put(crop_name, crop)
                        if index == 0 and cache.get(name) is not None:
                            if boxes:
                                original = jpeg
                                jpeg = await asyncio.to_thread(self._annotate, jpeg, (x, y, w, h))
                                if not current():
                                    return
                                cache.put(name + ".original", original)
                            cache.put(name, jpeg)
                        stats["matched_estimated"] += 1
                        matched_any = True
                        stats["last_estimated_error_ms"] = error
        except TimeoutError:
            stats["timeout"] += 1
        except (OSError, ValueError, TypeError):
            stats["failed"] += 1
        finally:
            if matched_any:
                stats["matched_requests"] += 1
            else:
                stats["fallback"] += 1

    @staticmethod
    def _annotate(jpeg: bytes, bounds: tuple[float, float, float, float]) -> bytes:
        x, y, w, h = bounds
        with Image.open(BytesIO(jpeg)) as image:
            draw = ImageDraw.Draw(image)
            iw, ih = image.size
            draw.rectangle((x * iw, y * ih, (x+w) * iw, (y+h) * ih),
                           outline="lime", width=max(2, iw // 500))
            out = BytesIO()
            image.save(out, "JPEG", quality=92)
            return out.getvalue()

    async def stop(self, camera: str) -> None:
        task = self.tasks.get(camera)
        if task:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
