"""Encode a separate Protect Medium stream from a local relay subscription."""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Callable

from PIL import Image, ImageDraw

from .aiport_flv import (
    _STREAM_NAME_PLACEHOLDER,
    FlvStreamRelay,
    LocalFlvSubscription,
    terminate_process,
)


class ProtectOverlayRelay(FlvStreamRelay):
    """Reuse the extended-FLV mux and sink lifecycle without opening an RTSP input."""

    def __init__(
        self, *, source: FlvStreamRelay, width: int, height: int,
        boxes: Callable[[float], list[tuple[float, ...]]], fps: int = 10, **kwargs,
    ) -> None:
        super().__init__(rtsp_url="", include_audio=False, **kwargs)
        self.source = source
        self.width = min(1280, width) // 2 * 2
        self.height = max(2, round(self.width * height / width / 2) * 2)
        if fps not in {5, 10}:
            raise ValueError("Overlay FPS must be 5 or 10")
        self.fps = fps
        self.boxes = boxes

    async def _stream_once(self) -> None:
        size = f"{self.width}x{self.height}"
        args = [
            self.ffmpeg_path, "-nostdin", "-loglevel", "error", "-filter_threads", "1",
            "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", size, "-r", str(self.fps), "-i", "pipe:0",
            "-an", "-c:v", "libx264", "-threads", "2", "-preset", "veryfast", "-tune", "zerolatency",
            "-pix_fmt", "yuv420p", "-g", str(self.fps), "-bf", "0", "-b:v", "2000k",
            "-maxrate", "2500k", "-bufsize", "2500k", "-f", "flv", "-flvflags", "no_duration_filesize",
            "-metadata", f"streamName={_STREAM_NAME_PLACEHOLDER}", "pipe:1",
        ]
        await self._stream_flv(args, feed=self._encode)

    async def _encode(self, writer: asyncio.StreamWriter) -> None:
        local = self.source.subscribe_local()
        decoder = feeder = None
        try:
            decoder = await asyncio.create_subprocess_exec(
                self.ffmpeg_path, "-nostdin", "-loglevel", "error", "-threads", "2", "-filter_threads", "1",
                "-f", "flv", "-analyzeduration", "500000", "-i", "pipe:0", "-an",
                "-vf", f"fps={self.fps},scale={self.width}:{self.height}",
                "-threads", "1", "-pix_fmt", "rgb24", "-f", "rawvideo", "pipe:1",
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            )
            assert decoder.stdin and decoder.stdout
            feeder = asyncio.create_task(local.feed(decoder.stdin))
            await self._draw_frames(local, decoder.stdout, writer)
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()
            local.close()
            if decoder and decoder.stdout:
                # Drain raw frames so process teardown cannot block on a full pipe.
                async def drain():
                    while await decoder.stdout.read(65536):
                        pass

                reader = asyncio.create_task(drain())
                try:
                    await terminate_process(decoder)
                finally:
                    reader.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await reader
            if feeder:
                await feeder

    async def _draw_frames(
        self, local: LocalFlvSubscription, reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
    ) -> None:
        w, h = self.width, self.height
        index = 0
        while self.active_channels and not local.closed:
            frame = await reader.readexactly(w * h * 3)
            timing = local.frame_timing((index + 0.5) * 1000 / self.fps, time.monotonic())
            index += 1
            wall = local.frame_wall_ms(timing[0]) if timing and timing[1] <= 1000 else None
            boxes = self.boxes(wall) if wall is not None else []
            if boxes:
                frame = await asyncio.to_thread(self._draw, frame, boxes)
            writer.write(frame)
            await writer.drain()

    def _draw(self, frame: bytes, boxes: list[tuple[float, ...]]) -> bytes:
        w, h = self.width, self.height
        image = Image.frombytes("RGB", (w, h), frame)
        draw = ImageDraw.Draw(image)
        for x, y, right, bottom in boxes:
            draw.rectangle(
                (x * (w - 1), y * (h - 1), right * (w - 1), bottom * (h - 1)),
                outline=(0, 255, 128), width=max(3, w // 320),
            )
        return image.tobytes()
