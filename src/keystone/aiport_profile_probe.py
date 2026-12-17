"""Bounded FFprobe sampling of paired relays and verified ONVIF profile URIs."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import signal
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .aiport_flv import FlvStreamRelay
from .ffmpeg_security import (
    ProfileMediaSecurityError,
    profile_media_environment,
    validate_profile_rtsp_url,
    verify_profile_media_tools,
)

_MAX_PROBE_OUTPUT_BYTES = 256 * 1024
_MAX_PROBE_STDERR_BYTES = 64 * 1024
_PROBE_INTERVAL_SECONDS = 2


def _stamp_observation(observed: dict[str, Any] | None) -> dict[str, Any] | None:
    if observed is None:
        return None
    return {**observed, "observedAt": datetime.now(UTC).isoformat()}


# This only classifies diagnostics. The AIO's patched libavformat rejects the
# response before following it; stderr inspection is not a security control.
_REDIRECT_RE = re.compile(
    rb"\bStatus\s+3\d\d:\s+Redirecting to\s+|"
    rb"RTSP redirects are disabled by Keystone|"
    rb"Cross-origin SDP (?:media )?control URI rejected"
)


class ProfileRefreshCoolingDown(Exception):
    def __init__(self, retry_after: float) -> None:
        super().__init__("ONVIF profile refresh is cooling down")
        self.retry_after = max(1.0, retry_after)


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


def _aspect_ratio(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    match = re.fullmatch(r"(\d{1,5}):(\d{1,5})", value)
    if match is None or int(match.group(1)) == 0 or int(match.group(2)) == 0:
        return None
    return value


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
    except (TypeError, ValueError):
        width = None
    try:
        height = int(stream.get("height") or 0) or None
    except (TypeError, ValueError):
        height = None
    try:
        decoded_frames = int(stream["nb_read_frames"])
    except (KeyError, TypeError, ValueError):
        decoded_frames = None
    codec = stream.get("codec_name")
    sample_aspect_ratio = stream.get("sample_aspect_ratio")
    display_aspect_ratio = stream.get("display_aspect_ratio")
    sample_aspect_ratio = _aspect_ratio(sample_aspect_ratio)
    display_aspect_ratio = _aspect_ratio(display_aspect_ratio)
    packet_records = (
        [packet for packet in packets if isinstance(packet, Mapping)]
        if isinstance(packets, list)
        else None
    )
    key_frame_observed = None
    if packet_records is not None and (
        not packet_records or any("flags" in packet for packet in packet_records)
    ):
        key_frame_observed = any("K" in str(packet.get("flags", "")) for packet in packet_records)

    return {
        "codec": codec if isinstance(codec, str) else None,
        "width": width,
        "height": height,
        "sampleAspectRatio": sample_aspect_ratio,
        "displayAspectRatio": display_aspect_ratio,
        "fps": fps,
        "bitrateKbps": bitrate,
        "sampleSeconds": round(duration, 2) if duration > 0 else None,
        "decodedFrames": decoded_frames,
        "mediaPackets": len(packet_records) if packet_records is not None else None,
        "keyFrameObserved": key_frame_observed,
    }


async def _read_probe_output(stream: asyncio.StreamReader) -> bytes:
    output = bytearray()
    while chunk := await stream.read(16 * 1024):
        output.extend(chunk)
        if len(output) > _MAX_PROBE_OUTPUT_BYTES:
            raise ValueError("ffprobe output limit exceeded")
    return bytes(output)


async def _watch_probe_stderr(stream: asyncio.StreamReader) -> bool:
    """Drain FFmpeg diagnostics without retaining them and flag any RTSP redirect."""
    observed = bytearray()
    while chunk := await stream.read(4096):
        observed.extend(chunk)
        if _REDIRECT_RE.search(observed):
            return True
        if len(observed) > _MAX_PROBE_STDERR_BYTES:
            raise ValueError("ffprobe diagnostic limit exceeded")
    return False


async def _partial_probe_output(task: asyncio.Task[bytes] | None) -> bytes:
    """Collect output already written before a timed-out probe is stopped."""
    if task is None:
        return b""
    try:
        return await asyncio.wait_for(asyncio.shield(task), timeout=0.25)
    except (TimeoutError, ValueError):
        return b""


def _partial_packet_evidence(raw: bytes) -> tuple[int | None, bool | None]:
    """Read only complete packet records from FFprobe's bounded, partial JSON."""
    text = raw.decode("utf-8", errors="ignore")
    match = re.search(r'"packets"\s*:\s*\[', text)
    if match is None:
        return None, None

    decoder = json.JSONDecoder()
    position = match.end()
    packets: list[Mapping[str, Any]] = []
    while position < len(text):
        while position < len(text) and text[position] in " \t\r\n,":
            position += 1
        if position >= len(text) or text[position] == "]":
            break
        try:
            packet, end = decoder.raw_decode(text, position)
        except json.JSONDecodeError:
            break
        if not isinstance(packet, Mapping):
            break
        packets.append(packet)
        position = end

    if not packets:
        return None, None
    keyframe = any("K" in str(packet.get("flags", "")) for packet in packets)
    return len(packets), keyframe


def _kill_probe_process(process: asyncio.subprocess.Process) -> None:
    if process.returncode is not None:
        return
    if os.name == "posix" and process.pid is not None:
        try:
            os.killpg(process.pid, signal.SIGKILL)
            return
        except ProcessLookupError:
            if process.returncode is not None:
                return
        except OSError:
            pass
    try:
        process.kill()
    except ProcessLookupError:
        pass


async def _run_probe_command(
    executable: str,
    args: list[str],
    *,
    timeout: float,
    env: dict[str, str] | None = None,
) -> tuple[int | None, bytes, bool, str]:
    """Run one bounded media command; never return or log stderr/RTSP diagnostics."""
    process: asyncio.subprocess.Process | None = None
    stdout_task: asyncio.Task[bytes] | None = None
    stderr_task: asyncio.Task[bool] | None = None
    wait_task: asyncio.Task[int] | None = None
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    try:
        process = await asyncio.create_subprocess_exec(
            executable,
            *args,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **({"env": env} if env is not None else {}),
            start_new_session=os.name == "posix",
        )
        assert process.stdout is not None and process.stderr is not None
        stdout_task = asyncio.create_task(_read_probe_output(process.stdout))
        stderr_task = asyncio.create_task(_watch_probe_stderr(process.stderr))
        wait_task = asyncio.create_task(process.wait())
        remaining = max(0.0, deadline - loop.time())

        done, _ = await asyncio.wait(
            (wait_task, stderr_task),
            timeout=remaining,
            return_when=asyncio.FIRST_COMPLETED,
        )
        if not done:
            _kill_probe_process(process)
            await process.wait()
            return None, await _partial_probe_output(stdout_task), False, "timeout"
        if stderr_task.done() and stderr_task.result():
            _kill_probe_process(process)
            await process.wait()
            return process.returncode, b"", True, "redirect_rejected"

        remaining = max(0.0, deadline - asyncio.get_running_loop().time())
        if not wait_task.done():
            await asyncio.wait_for(wait_task, timeout=remaining)
        if not stderr_task.done():
            remaining = max(0.0, deadline - asyncio.get_running_loop().time())
            await asyncio.wait_for(stderr_task, timeout=remaining)
        if stderr_task.result():
            return process.returncode, b"", True, "redirect_rejected"
        remaining = max(0.01, deadline - asyncio.get_running_loop().time())
        output = await asyncio.wait_for(stdout_task, timeout=remaining)
        return process.returncode, output, False, "completed"
    except TimeoutError:
        if process is not None:
            _kill_probe_process(process)
            await process.wait()
        returncode = None
        return returncode, await _partial_probe_output(stdout_task), False, "timeout"
    except (OSError, ValueError):
        return None, b"", False, "probe_failed"
    finally:
        if process is not None:
            _kill_probe_process(process)
            if process.returncode is None:
                await process.wait()
        for task in (stdout_task, stderr_task, wait_task):
            if task is not None and not task.done():
                task.cancel()
        pending = [
            task
            for task in (stdout_task, stderr_task, wait_task)
            if task is not None and not task.done()
        ]
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)


async def probe_paired_relay(
    ffprobe_path: str,
    relay: FlvStreamRelay,
    *,
    timeout: float = 5.0,
    read_interval: int | None = None,
) -> dict[str, Any] | None:
    """Sample the existing relay through local FLV fan-out; never open another RTSP session."""
    interval = read_interval or _PROBE_INTERVAL_SECONDS
    if not 0 < interval < timeout:
        raise ValueError("Relay probe interval must be positive and shorter than its timeout")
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
            "-count_frames",
            "-read_intervals",
            f"%+{interval}",
            "-show_streams",
            "-show_packets",
            "-show_entries",
            "stream=codec_name,width,height,sample_aspect_ratio,display_aspect_ratio,nb_read_frames:packet=pts_time,size,flags",
            "-of",
            "json",
            "-f",
            "flv",
            "-i",
            "pipe:0",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            start_new_session=os.name == "posix",
        )
        assert process.stdin is not None and process.stdout is not None
        feeder = asyncio.create_task(subscription.feed(process.stdin))
        stdout_task = asyncio.create_task(_read_probe_output(process.stdout))
        await asyncio.wait_for(process.wait(), timeout=timeout)
        output = await asyncio.wait_for(stdout_task, timeout=0.25)
        await asyncio.gather(feeder, return_exceptions=True)
        if process.returncode != 0:
            return None
        return _stamp_observation(parse_ffprobe_video(output))
    except (OSError, ValueError, TimeoutError):
        return None
    finally:
        subscription.close()
        if process is not None and process.returncode is None:
            _kill_probe_process(process)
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
    timeout: float = 60.0,
) -> dict[str, Any] | None:
    """Sample one profile over TCP and reject RTSP redirects without logging diagnostics."""
    if not 0 < timeout <= 60:
        raise ValueError("RTSP probe timeout must be between 0 and 60 seconds")
    validate_profile_rtsp_url(rtsp_url)
    verify_profile_media_tools(
        str(Path(ffprobe_path).with_name("ffmpeg")), ffprobe_path=ffprobe_path
    )
    return await _probe_rtsp_metadata(
        ffprobe_path, rtsp_url, transport="tcp", timeout=timeout
    )


async def _probe_rtsp_metadata(
    ffprobe_path: str,
    rtsp_url: str,
    *,
    transport: str,
    timeout: float,
) -> dict[str, Any] | None:
    if transport != "tcp":
        raise ValueError("Independent profile probes require RTSP over TCP")
    validate_profile_rtsp_url(rtsp_url)
    args = [
        "-hide_banner",
        "-v",
        "info",
        "-protocol_whitelist",
        "rtsp,tcp,tls",
        "-max_alloc",
        "67108864",
        "-threads",
        "1",
        "-rtsp_transport",
        transport,
        "-rw_timeout",
        str(max(1, int(timeout * 1_000_000))),
        "-probesize",
        "2000000",
        "-analyzeduration",
        "2000000",
        "-select_streams",
        "v:0",
        "-read_intervals",
        f"%+{max(_PROBE_INTERVAL_SECONDS, min(8, int(timeout / 2)))}",
        "-show_streams",
        "-show_packets",
        "-show_entries",
        "stream=codec_name,width,height,sample_aspect_ratio,display_aspect_ratio:packet=pts_time,size,flags",
        "-of",
        "json",
        rtsp_url,
    ]
    returncode, output, redirected, status = await _run_probe_command(
        ffprobe_path, args, timeout=timeout, env=profile_media_environment()
    )
    if status != "completed" or redirected or returncode != 0:
        return None
    return _stamp_observation(parse_ffprobe_video(output))


async def verify_rtsp_profile_transport(
    ffprobe_path: str,
    ffmpeg_path: str,
    rtsp_url: str,
    *,
    transport: str,
    timeout: float = 60.0,
) -> dict[str, Any]:
    """Verify RTSP negotiation, packets, a keyframe and decoded frames within 60 seconds.

    FFmpeg diagnostics are consumed only in memory. Any redirect is rejected, and the report
    contains no URL, host, credential, stderr or authentication response. FFprobe counts decoded
    frames in the same bounded RTSP session, avoiding a second connection for playback proof.
    """
    if transport != "tcp":
        raise ValueError("Independent profile verification requires RTSP over TCP")
    if not 0 < timeout <= 60:
        raise ValueError("RTSP probe timeout must be between 0 and 60 seconds")
    loop = asyncio.get_running_loop()
    started_at = loop.time()
    try:
        validate_profile_rtsp_url(rtsp_url)
        verify_profile_media_tools(ffmpeg_path, ffprobe_path=ffprobe_path)
    except ProfileMediaSecurityError:
        return {
            "transport": transport,
            "status": "failed",
            "probeStage": "preflight",
            "probeComplete": False,
            "rtspNegotiated": None,
            "mediaPackets": None,
            "keyFrameObserved": None,
            "decodedFrames": None,
            "observed": None,
            "redirectRejected": False,
            "reason": "media_tool_or_source_unverified",
        }
    result: dict[str, Any] = {
        "transport": transport,
        "status": "not_observed",
        "probeStage": "ffprobe_count_frames",
        "probeComplete": False,
        "rtspNegotiated": None,
        "mediaPackets": None,
        "keyFrameObserved": None,
        "decodedFrames": None,
        "observed": None,
        "redirectRejected": False,
        "reason": "probe_budget_exhausted",
        "probeAttemptedAt": datetime.now(UTC).isoformat(),
        "probeAttempts": 0,
        "probeExitCode": None,
        "probeElapsedMs": None,
    }
    # Count packets rather than waiting for a media timestamp interval: some cameras
    # deliver packets with a slow or discontinuous clock, so a time interval may never
    # finish. A completed probe with a keyframe and decoded frames is still required.
    packet_limit = 4
    attempt_budget = 12.0
    for _attempt in range(4):
        remaining = timeout - (loop.time() - started_at)
        if remaining <= 2.5:
            break
        command_timeout = min(remaining - 1.0, attempt_budget)
        args = [
            "-hide_banner",
            "-v",
            "info",
            "-protocol_whitelist",
            "rtsp,tcp,tls",
            "-max_alloc",
            "67108864",
            "-threads",
            "1",
            "-rtsp_transport",
            transport,
            "-rw_timeout",
            str(max(1, int(command_timeout * 1_000_000))),
            "-probesize",
            "4000000",
            "-analyzeduration",
            "4000000",
            "-select_streams",
            "v:0",
            "-count_frames",
            "-read_intervals",
            f"%+#{packet_limit}",
            "-show_streams",
            "-show_packets",
            "-show_entries",
            "stream=codec_name,width,height,sample_aspect_ratio,display_aspect_ratio,nb_read_frames:packet=pts_time,size,flags",
            "-of",
            "json",
            rtsp_url,
        ]
        returncode, output, redirected, probe_status = await _run_probe_command(
            ffprobe_path, args, timeout=command_timeout, env=profile_media_environment()
        )
        result.update(
            probeAttempts=_attempt + 1,
            probeExitCode=returncode,
            probeElapsedMs=round((loop.time() - started_at) * 1000, 2),
        )
        if redirected:
            result.update(status="incompatible", redirectRejected=True, reason="rtsp_redirect_rejected")
            return result
        if probe_status == "timeout":
            packets, keyframe = _partial_packet_evidence(output)
            result.update(
                status="not_observed",
                probeComplete=False,
                rtspNegotiated=True if packets is not None else result["rtspNegotiated"],
                mediaPackets=packets if packets is not None else result["mediaPackets"],
                keyFrameObserved=keyframe if keyframe is not None else result["keyFrameObserved"],
                reason="probe_timeout",
            )
            packet_limit *= 2
            attempt_budget *= 2
            continue
        if probe_status != "completed" or returncode != 0:
            result.update(status="failed", reason="probe_failed")
            return result
        try:
            payload = json.loads(output)
        except (UnicodeDecodeError, json.JSONDecodeError):
            result.update(status="failed", reason="invalid_probe_output")
            return result
        if not isinstance(payload, Mapping):
            result.update(status="failed", reason="invalid_probe_output")
            return result
        result.update(probeComplete=True, rtspNegotiated=True)
        streams = payload.get("streams")
        if not isinstance(streams, list) or not streams:
            result.update(
                status="incompatible",
                mediaPackets=0,
                keyFrameObserved=False,
                decodedFrames=0,
                reason="no_video_stream",
            )
            return result
        observed = parse_ffprobe_video(output)
        result["observed"] = _stamp_observation(observed)
        decoded_frames = (observed or {}).get("decodedFrames")
        result["decodedFrames"] = decoded_frames if isinstance(decoded_frames, int) else None
        packets = payload.get("packets")
        packets = packets if isinstance(packets, list) else []
        result["mediaPackets"] = len(packets)
        result["keyFrameObserved"] = any(
            isinstance(packet, Mapping) and "K" in str(packet.get("flags", ""))
            for packet in packets
        )
        if result["mediaPackets"] and result["keyFrameObserved"] and isinstance(decoded_frames, int) and decoded_frames > 0:
            result.update(status="playable", verification="ffprobe_count_frames")
            result.pop("reason", None)
            return result
        if not result["mediaPackets"]:
            result["reason"] = "no_media_packets"
        elif not result["keyFrameObserved"]:
            result["reason"] = "no_keyframe_observed"
        elif not isinstance(decoded_frames, int):
            result["reason"] = "decoded_frame_count_unavailable"
        else:
            result["reason"] = "no_decoded_frame"
        result["status"] = "not_observed"
        packet_limit *= 2
        attempt_budget *= 2
    return result
