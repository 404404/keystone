"""Bounded FFprobe sampling of paired relays and verified ONVIF profile URIs."""

from __future__ import annotations

import asyncio
import json
import shutil
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .aiport_flv import FlvStreamRelay

_MAX_PROBE_OUTPUT_BYTES = 256 * 1024
_PROBE_INTERVAL_SECONDS = 2


def resolve_ffprobe(ffmpeg_path: str) -> str | None:
    """Find ffprobe beside the configured FFmpeg executable or on PATH."""
    sibling = Path(ffmpeg_path).with_name("ffprobe")
    if sibling.is_file():
        return str(sibling)
    return shutil.which("ffprobe")


def _rate(value: Any) -> float | None:
    if not isinstance(value, str) or "/" not in value:
        return None
    numerator, denominator = value.split("/", 1)
    try:
        num, den = float(numerator), float(denominator)
    except ValueError:
        return None
    return num / den if den else None


def parse_ffprobe_video(raw: bytes) -> dict[str, Any] | None:
    """Return measured stream parameters, with rates estimated from sampled packets."""
    try:
        payload = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(payload, Mapping):
        return None
    streams = payload.get("streams")
    if not isinstance(streams, list) or not streams or not isinstance(streams[0], Mapping):
        return None

    stream = streams[0]
    packets = payload.get("packets")
    samples: list[tuple[float, int]] = []
    if isinstance(packets, list):
        for packet in packets:
            if not isinstance(packet, Mapping):
                continue
            try:
                pts = float(packet["pts_time"])
                size = int(packet["size"])
            except (KeyError, TypeError, ValueError):
                continue
            if size > 0:
                samples.append((pts, size))

    duration = samples[-1][0] - samples[0][0] if len(samples) > 1 else 0.0
    fps = round((len(samples) - 1) / duration, 2) if duration > 0 else None
    bitrate = round(sum(size for _, size in samples) * 8 / duration / 1000, 1) if duration > 0 else None

    try:
        width = int(stream.get("width") or 0) or None
        height = int(stream.get("height") or 0) or None
    except (TypeError, ValueError):
        width = height = None
    codec = stream.get("codec_name")
    return {
        "codec": codec if isinstance(codec, str) else None,
        "width": width,
        "height": height,
        "fps": fps,
        "bitrateKbps": bitrate,
        "sampleSeconds": round(duration, 2) if duration > 0 else None,
    }


async def _read_probe_output(stream: asyncio.StreamReader) -> bytes:
    output = bytearray()
    while chunk := await stream.read(16 * 1024):
        output.extend(chunk)
        if len(output) > _MAX_PROBE_OUTPUT_BYTES:
            raise ValueError("ffprobe output limit exceeded")
    return bytes(output)


async def probe_paired_relay(
    ffprobe_path: str,
    relay: FlvStreamRelay,
    *,
    timeout: float = 5.0,
) -> dict[str, Any] | None:
    """Sample the existing relay through local FLV fan-out; never open another RTSP session."""
    if relay.avc_incompatible or relay.unavailable:
        return None

    subscription = relay.subscribe_local()
    if subscription.closed:
        return None

    process: asyncio.subprocess.Process | None = None
    feeder: asyncio.Task[None] | None = None
    stdout_task: asyncio.Task[bytes] | None = None

    try:
        process = await asyncio.create_subprocess_exec(
            ffprobe_path,
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-read_intervals",
            f"%+{_PROBE_INTERVAL_SECONDS}",
            "-show_streams",
            "-show_packets",
            "-show_entries",
            "stream=codec_name,width,height:packet=pts_time,size",
            "-of",
            "json",
            "-f",
            "flv",
            "-i",
            "pipe:0",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        assert process.stdin is not None and process.stdout is not None
        feeder = asyncio.create_task(subscription.feed(process.stdin))
        stdout_task = asyncio.create_task(_read_probe_output(process.stdout))
        await asyncio.wait_for(process.wait(), timeout=timeout)
        output = await asyncio.wait_for(stdout_task, timeout=0.25)
        await asyncio.gather(feeder, return_exceptions=True)
        if process.returncode != 0:
            return None
        return parse_ffprobe_video(output)
    except (OSError, ValueError, TimeoutError):
        return None
    finally:
        subscription.close()
        if process is not None and process.returncode is None:
            process.kill()
            await process.wait()
        if feeder is not None and not feeder.done():
            feeder.cancel()
            await asyncio.gather(feeder, return_exceptions=True)
        if stdout_task is not None and not stdout_task.done():
            stdout_task.cancel()
            await asyncio.gather(stdout_task, return_exceptions=True)


async def probe_rtsp_profile(
    ffprobe_path: str,
    rtsp_url: str,
    *,
    timeout: float = 5.0,
) -> dict[str, Any] | None:
    """Sample a candidate ONVIF URI without logging or returning its URL."""
    process: asyncio.subprocess.Process | None = None
    stdout_task: asyncio.Task[bytes] | None = None

    try:
        process = await asyncio.create_subprocess_exec(
            ffprobe_path,
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-read_intervals",
            f"%+{_PROBE_INTERVAL_SECONDS}",
            "-show_streams",
            "-show_packets",
            "-show_entries",
            "stream=codec_name,width,height:packet=pts_time,size",
            "-of",
            "json",
            rtsp_url,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        assert process.stdout is not None
        stdout_task = asyncio.create_task(_read_probe_output(process.stdout))
        await asyncio.wait_for(process.wait(), timeout=timeout)
        output = await asyncio.wait_for(stdout_task, timeout=0.25)
        if process.returncode != 0:
            return None
        return parse_ffprobe_video(output)
    except (OSError, ValueError, TimeoutError):
        return None
    finally:
        if process is not None and process.returncode is None:
            process.kill()
            await process.wait()
        if stdout_task is not None and not stdout_task.done():
            stdout_task.cancel()
            await asyncio.gather(stdout_task, return_exceptions=True)
