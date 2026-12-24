"""Authenticated, on-demand previews of an existing local FLV relay."""
from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections import OrderedDict, deque
from collections.abc import Callable
from dataclasses import dataclass, field

from aiohttp import web

from .aiport_flv import FlvStreamRelay, terminate_process

Box = tuple[float, float, float, float]
Tracks = dict[int, tuple[str, Box]]


def boxes_at(samples: deque[tuple[int, int, Tracks]], wall_ms: int, generation: int,
             ttl_ms: int = 1500) -> list[tuple[str, Box]]:
    """Interpolate only matching tracks in one generation and a bounded time window."""
    later = None
    for stamp, gen, tracks in reversed(samples):
        if gen != generation:
            continue
        if stamp > wall_ms:
            later = (stamp, tracks)
            continue
        if wall_ms - stamp > ttl_ms:
            return []
        result = []
        for key, (kind, box) in tracks.items():
            other = later[1].get(key) if later and later[0] - stamp <= ttl_ms else None
            if other and other[0] == kind and later and later[0] > stamp:
                ratio = (wall_ms - stamp) / (later[0] - stamp)
                box = tuple(a + ratio * (b - a) for a, b in zip(box, other[1], strict=True))
            result.append((kind, box))
        return result
    return []


@dataclass
class Preview:
    queues: set[asyncio.Queue[bytes]] = field(default_factory=set)
    samples: deque[tuple[int, int, Tracks]] = field(default_factory=lambda: deque(maxlen=8))
    task: asyncio.Task[None] | None = None
    relay: FlvStreamRelay | None = None
    frame_times: deque[float] = field(default_factory=lambda: deque(maxlen=32))
    error: str | None = None
    closing: bool = False


class LivePreviews:
    def __init__(self) -> None:
        self.cameras: dict[str, Preview] = {}
        self.errors: OrderedDict[str, str | None] = OrderedDict()

    def status(self, camera: str, *, available: bool) -> dict:
        state = self.cameras.get(camera)
        now = time.monotonic()
        times = [t for t in state.frame_times if now - t <= 2] if state else []
        fps = (round((len(times) - 1) / (times[-1] - times[0]), 2)
               if len(times) > 1 and times[-1] > times[0] else None)
        return {"available": available, "viewers": len(state.queues) if state else 0,
                "decoderRunning": bool(state and state.task and not state.task.done()),
                "actualFps": fps, "lastError": (state.error if state else self.errors.get(camera)),
                "resourcesReleased": state is None}

    def _remember(self, camera: str, error: str | None) -> None:
        self.errors.pop(camera, None)
        self.errors[camera] = error
        if len(self.errors) > 128:
            self.errors.popitem(last=False)

    def note(self, camera: str, stamp: int | None, generation: int, tracks: Tracks) -> None:
        state = self.cameras.get(camera)
        if state and stamp is not None:
            state.samples.append((stamp, generation, tracks))

    async def stream(self, request: web.Request, camera: str, relay: FlvStreamRelay,
                     args: list[str], generation: Callable[[], int],
                     current: Callable[[], bool], authorize: Callable[[], object],
                     fps: int = 5) -> web.StreamResponse:
        state = self.cameras.get(camera)
        if state and (state.relay is not relay or state.closing):
            raise web.HTTPConflict(text="Preview source changed")
        if state is None:
            state = self.cameras[camera] = Preview(relay=relay)
        queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=1)
        state.queues.add(queue)
        response = web.StreamResponse(headers={
            "Content-Type": "application/octet-stream", "Cache-Control": "no-store",
            "X-Accel-Buffering": "no", "Cross-Origin-Resource-Policy": "same-origin",
        })
        try:
            await response.prepare(request)
            if state.task is None:
                state.task = asyncio.create_task(self._decode(state, relay, args, generation, current, fps))
            while current():
                authorize()
                try:
                    packet = await asyncio.wait_for(queue.get(), 2)
                except TimeoutError:
                    if state.task and state.task.done():
                        break
                    continue
                if not packet:
                    break
                await asyncio.wait_for(response.write(packet), 3)
        except (ConnectionError, TimeoutError, web.HTTPException):
            pass
        finally:
            state.queues.discard(queue)
            if not state.queues and not state.closing and self.cameras.get(camera) is state:
                await self.close(camera)
        return response

    @staticmethod
    def _broadcast(state: Preview, data: bytes) -> None:
        for queue in state.queues:
            if queue.full():
                queue.get_nowait()
            queue.put_nowait(data)

    async def _decode(self, state: Preview, relay: FlvStreamRelay, args: list[str],
                      generation: Callable[[], int], current: Callable[[], bool], fps: int) -> None:
        local = relay.subscribe_local()
        proc = feeder = None
        try:
            proc = await asyncio.create_subprocess_exec(
                *args, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            assert proc.stdin and proc.stdout
            feeder = asyncio.create_task(local.feed(proc.stdin))
            buf = bytearray()
            index = 0
            while state.queues and current():
                chunk = await asyncio.wait_for(proc.stdout.read(65536), 10)
                if not chunk:
                    if state.queues and current():
                        state.error = "decoder_eof"
                    break
                buf.extend(chunk)
                if len(buf) > 16 * 1024 * 1024:
                    state.error = "decoder_buffer_limit"
                    break
                while True:
                    start = buf.find(b"\xff\xd8")
                    end = buf.find(b"\xff\xd9", start + 2) if start >= 0 else -1
                    if end < 0:
                        break
                    jpeg = bytes(buf[start:end + 2])
                    del buf[:end + 2]
                    timing = local.frame_timing((index + 0.5) * 1000 / fps, time.monotonic())
                    index += 1
                    if timing is None or timing[1] > 1000:
                        continue
                    wall = local.frame_wall_ms(timing[0])
                    boxes = boxes_at(state.samples, wall, generation()) if wall is not None else []
                    header = json.dumps(boxes, separators=(",", ":")).encode() + b"\n"
                    state.frame_times.append(time.monotonic())
                    self._broadcast(state, (len(header) + len(jpeg)).to_bytes(4, "big") + header + jpeg)
        except TimeoutError:
            state.error = "decoder_timeout"
        except OSError:
            state.error = "decoder_failed"
        finally:
            self._broadcast(state, b"")
            local.close()
            await terminate_process(proc)
            if feeder:
                feeder.cancel()
                with contextlib.suppress(asyncio.CancelledError, OSError):
                    await feeder

    async def close(self, camera: str) -> None:
        state = self.cameras.get(camera)
        if state and not state.closing:
            state.closing = True
            self._broadcast(state, b"")
            if state.task:
                state.task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await state.task
            self._remember(camera, state.error)
            if self.cameras.get(camera) is state:
                self.cameras.pop(camera, None)
