"""FLV v1 + AMF0 onClockSync relay for UniFi Protect AI Port video ingest (:7550)."""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import logging
import re
import ssl
import struct
import time
from collections.abc import Callable
from urllib.parse import parse_qs, urlsplit

from .tls import cert_fingerprint_sha256, normalize_fingerprint

LOG = logging.getLogger(__name__)

_CRED_URL_RE = re.compile(
    r"((?:rtsp|rtsps|http|https|ws|wss)://[^:\s/@]+:)[^@\s/]+(@)",
    re.IGNORECASE,
)
_TOKEN_QS_RE = re.compile(r"([?&]token=)[^&\s'\"]+", re.IGNORECASE)


def redact_credentials(text: str) -> str:
    """Redact user:password@ credentials and ?token= values before logging or storing errors."""
    return _TOKEN_QS_RE.sub(r"\1***", _CRED_URL_RE.sub(r"\1***\2", text))

_FLV_TAG_HEADER = struct.Struct(">B3s3sB3s")
_FLV_AUDIO = 0x08
_FLV_VIDEO = 0x09
_FLV_SCRIPT = 0x12


async def terminate_process(
    proc: asyncio.subprocess.Process | None, *, timeout: float = 2.0
) -> None:
    """Reliably terminate and reap an async subprocess even during task cancellation."""
    if proc is None or proc.returncode is not None:
        return
    with contextlib.suppress(ProcessLookupError):
        proc.terminate()
    try:
        await asyncio.shield(asyncio.wait_for(proc.wait(), timeout=timeout))
    except (TimeoutError, asyncio.CancelledError):
        pass
    if proc.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        with contextlib.suppress(TimeoutError, asyncio.CancelledError, ProcessLookupError):
            await asyncio.shield(asyncio.wait_for(proc.wait(), timeout=2.0))


def _amf0_key(name: str) -> bytes:
    raw = name.encode("utf-8")
    return struct.pack(">H", len(raw)) + raw


def _amf0_string(value: str) -> bytes:
    raw = value.encode("utf-8")
    return b"\x02" + struct.pack(">H", len(raw)) + raw


def _amf0_number(value: float) -> bytes:
    return b"\x00" + struct.pack(">d", float(value))


def encode_amf0_object(mapping: dict[str, float | str]) -> bytes:
    """Encode a flat dict of floats/strings as an AMF0 Object (0x03 ... 0x000009)."""
    parts = [b"\x03"]
    for key, val in mapping.items():
        parts.append(_amf0_key(key))
        if isinstance(val, str):
            parts.append(_amf0_string(val))
        else:
            parts.append(_amf0_number(val))
    parts.append(b"\x00\x00\x09")
    return b"".join(parts)


_EXTENDED_TRAILER = struct.Struct(">IIq")


class _AudioHeaderTimeoutError(TimeoutError):
    """Raised when FFmpeg hangs waiting for a silent/muted RTSP audio track."""


def build_extended_trailer(dts_ms: int, *, clockrate: int = 1000, cts: int = 0) -> bytes:
    """Build UniFi Protect extendedFlv 16-byte tag trailer (clockrate, cts, dts)."""
    return _EXTENDED_TRAILER.pack(clockrate, cts, max(0, int(dts_ms)))


def build_flv_tag(
    tag_type: int,
    payload: bytes,
    timestamp_ms: int,
    *,
    extended: bool = True,
) -> bytes:
    """Wrap a payload into an FLV v1 (or Protect extendedFlv) tag."""
    ts = max(0, int(timestamp_ms)) & 0xFFFFFFFF
    size = len(payload)
    header = bytes(
        [
            tag_type & 0xFF,
            (size >> 16) & 0xFF,
            (size >> 8) & 0xFF,
            size & 0xFF,
            (ts >> 16) & 0xFF,
            (ts >> 8) & 0xFF,
            ts & 0xFF,
            (ts >> 24) & 0xFF,
            0,
            0,
            0,
        ]
    )
    prev_size = struct.pack(">I", 11 + size)
    if extended:
        return header + payload + prev_size + build_extended_trailer(timestamp_ms)
    return header + payload + prev_size


def build_clock_sync_tag(stream_clock_ms: int, wall_clock_ms: int) -> bytes:
    """Build Protect ms (:7550) onClockSync AMF0 script data tag."""
    payload = _amf0_string("onClockSync") + encode_amf0_object(
        {
            "streamClock": float(stream_clock_ms),
            "streamClockBase": 0.0,
            "wallClock": float(wall_clock_ms),
        }
    )
    return build_flv_tag(_FLV_SCRIPT, payload, stream_clock_ms)


def parse_flv_destination(destination: str) -> tuple[str, int, bool]:
    """Parse Protect ChangeVideoSettings destination tcp://host:port?... -> (host, port, encrypted)."""
    parsed = urlsplit(destination)
    if parsed.scheme not in {"tcp", "tls"} or not parsed.hostname or not parsed.port:
        raise ValueError(f"Unsupported FLV destination: {destination!r}")
    qs = parse_qs(parsed.query)
    encrypted = parsed.scheme == "tls" or (qs.get("encrypted", ["false"])[0].lower() == "true")
    return parsed.hostname, parsed.port, encrypted


def normalize_avc_sequence_header(data: bytes) -> bytes:
    """Canonicalize FLV AVC sequence headers to single-SPS / single-PPS for Protect ms.

    Protect's EvoStream ``InitializeRTMPVideoCapabilities`` assumes exactly 1 SPS and
    1 PPS in ``AVCDecoderConfigurationRecord``; cameras or relays (e.g. Scrypted Nest)
    that emit duplicate SPS/PPS entries or trailing profile-extension bytes cause it to
    misread the PPS length and drop the ingest connection.
    """
    if len(data) < 13 or data[0] != 0x17 or data[1] != 0x00 or data[5] != 0x01:
        return data
    pos = 10
    num_sps = data[pos] & 0x1F
    pos += 1
    if num_sps < 1:
        return data
    sps_list: list[bytes] = []
    for _ in range(num_sps):
        if pos + 2 > len(data):
            return data
        sps_len = (data[pos] << 8) | data[pos + 1]
        pos += 2
        if pos + sps_len > len(data):
            return data
        sps_list.append(data[pos : pos + sps_len])
        pos += sps_len
    if pos >= len(data):
        return data
    num_pps = data[pos]
    pos += 1
    if num_pps < 1:
        return data
    pps_list: list[bytes] = []
    for _ in range(num_pps):
        if pos + 2 > len(data):
            return data
        pps_len = (data[pos] << 8) | data[pos + 1]
        pos += 2
        if pos + pps_len > len(data):
            return data
        pps_list.append(data[pos : pos + pps_len])
        pos += pps_len
    if num_sps == 1 and num_pps == 1 and pos == len(data):
        return data
    sps0 = sps_list[0]
    pps0 = pps_list[0]
    return (
        data[:10]
        + b"\xe1"
        + struct.pack(">H", len(sps0))
        + sps0
        + b"\x01"
        + struct.pack(">H", len(pps0))
        + pps0
    )


def _rewrite_metadata_stream_name(data: bytes, stream_name: str) -> bytes:
    """Ensure onMetaData uses exact camelCase 'streamName' key expected by Protect ms."""
    needle = b"\x00\x0astreamname\x02"
    if needle in data:
        return data.replace(needle, b"\x00\x0astreamName\x02", 1)
    return data


class FlvStreamRelay:
    """Zero-video-transcode RTSP -> extendedFlv TCP relay with onClockSync injection."""

    def __init__(
        self,
        *,
        ffmpeg_path: str,
        device_id: str,
        rtsp_url: str,
        destination: str,
        stream_name: str,
        include_audio: bool = True,
        client_ssl_context: ssl.SSLContext | None = None,
        expected_fingerprint: str | None = None,
        clock_offset_ms: Callable[[], int] | None = None,
    ) -> None:
        self.ffmpeg_path = ffmpeg_path
        self.device_id = device_id
        self.rtsp_url = rtsp_url
        self.destination = destination
        self.stream_name = stream_name
        self.include_audio = include_audio
        self._use_audio = include_audio
        self.client_ssl_context = client_ssl_context
        self.expected_fingerprint = (
            normalize_fingerprint(expected_fingerprint) if expected_fingerprint else None
        )
        self._clock_offset_ms = clock_offset_ms or (lambda: 0)

        self._task: asyncio.Task[None] | None = None
        self._proc: asyncio.subprocess.Process | None = None
        self._stopped = False

        self.running = False
        self.last_stream_clock_ms = 0
        self.last_wall_clock_ms = 0
        self.bytes_sent = 0
        self.restarts = 0
        self.last_error: str | None = None

    def current_clocks(self) -> tuple[int, int]:
        """Return synchronized (wall_ms, stream_ms) for EventSmartDetect payloads."""
        now_wall = int(time.time() * 1000) + self._clock_offset_ms()
        if self.last_wall_clock_ms > 0:
            delta = max(0, now_wall - self.last_wall_clock_ms)
            return now_wall, self.last_stream_clock_ms + delta
        return now_wall, self.last_stream_clock_ms

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stopped = False
        self._task = asyncio.create_task(self._run_loop(), name=f"keystone-flv-{self.device_id}")

    async def stop(self) -> None:
        self._stopped = True
        proc = self._proc
        if proc is not None and proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.terminate()
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        await terminate_process(proc)
        self._proc = None
        self.running = False

    async def _run_loop(self) -> None:
        backoff = 1.0
        while not self._stopped:
            try:
                await self._stream_once()
                backoff = 1.0
            except asyncio.CancelledError:
                raise
            except _AudioHeaderTimeoutError:
                self._use_audio = False
                self.last_error = "RTSP audio track silent; switched to video-only"
                LOG.info(
                    "FLV header timed out with audio enabled for %s (%s); falling back to video-only",
                    self.device_id,
                    self.stream_name,
                )
                backoff = 0.5
            except Exception as exc:
                self.last_error = redact_credentials(f"{type(exc).__name__}: {exc}")
                LOG.warning(
                    "FLV relay for %s (%s) interrupted (%s); retrying in %.0fs",
                    self.device_id,
                    self.stream_name,
                    self.last_error,
                    backoff,
                )
                backoff = min(15.0, backoff * 2)
            finally:
                self.running = False
                self.restarts += 1
            if not self._stopped:
                await asyncio.sleep(backoff)

    async def _stream_once(self) -> None:
        host, port, encrypted = parse_flv_destination(self.destination)
        ssl_ctx = self.client_ssl_context if encrypted else None
        if encrypted and (ssl_ctx is None or not self.expected_fingerprint):
            raise ssl.SSLError("Encrypted FLV relay requires client_ssl_context and expected_fingerprint")

        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port, ssl=ssl_ctx),
            timeout=10.0,
        )
        if encrypted:
            ssl_obj = writer.get_extra_info("ssl_object")
            der = ssl_obj.getpeercert(binary_form=True) if ssl_obj is not None else None
            if not der:
                writer.close()
                with contextlib.suppress(Exception):
                    await writer.wait_closed()
                raise ssl.SSLError("Encrypted FLV peer presented no TLS certificate")
            actual = cert_fingerprint_sha256(der)
            assert self.expected_fingerprint is not None
            if not hmac.compare_digest(actual, self.expected_fingerprint):
                writer.close()
                with contextlib.suppress(Exception):
                    await writer.wait_closed()
                raise ssl.SSLError(
                    f"Encrypted FLV peer certificate pin mismatch: expected "
                    f"{self.expected_fingerprint[:16]}..., got {actual[:16]}..."
                )
        # Keep reader reference so transport doesn't warn; Protect ms sends nothing back on :7550
        _ = reader

        args = [
            self.ffmpeg_path,
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-fflags",
            "+genpts+nobuffer",
            "-rtsp_transport",
            "tcp",
            "-probesize",
            "1000000",
            "-analyzeduration",
            "2000000",
            "-i",
            self.rtsp_url,
            "-map",
            "0:v:0",
            "-c:v",
            "copy",
        ]
        if self._use_audio:
            args.extend(["-map", "0:a:0?", "-c:a", "aac", "-ar", "48000", "-ac", "1", "-b:a", "64k"])
        else:
            args.append("-an")
        args.extend(
            [
                "-f",
                "flv",
                "-flvflags",
                "no_duration_filesize",
                "-metadata",
                f"streamName={self.stream_name}",
                "pipe:1",
            ]
        )

        proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        self._proc = proc
        assert proc.stdout is not None
        stderr_task = asyncio.create_task(self._drain_stderr(proc))
        try:
            # Read 9-byte FLV header + 4-byte PreviousTagSize0; set Protect extendedFormat bit (0x02)
            try:
                flv_head = await asyncio.wait_for(
                    proc.stdout.readexactly(13),
                    timeout=10.0 if self._use_audio else 15.0,
                )
            except TimeoutError as exc:
                if self._use_audio:
                    raise _AudioHeaderTimeoutError("timed out waiting for FLV header with audio") from exc
                raise
            if not flv_head.startswith(b"FLV"):
                raise RuntimeError(f"FFmpeg did not emit FLV header: {flv_head[:4]!r}")
            ext_head = bytes([*flv_head[:4], (flv_head[4] & 0x05) | 0x02, *flv_head[5:]])
            writer.write(ext_head)
            await writer.drain()
            self.bytes_sent += len(ext_head)
            self.running = True
            self.last_error = None
            LOG.info(
                "FLV relay active for %s -> %s:%d (streamName=%s, encrypted=%s)",
                self.device_id,
                host,
                port,
                self.stream_name,
                encrypted,
            )

            sent_clock_sync = False
            last_sync_mono = 0.0

            while not self._stopped:
                tag_hdr = await asyncio.wait_for(proc.stdout.readexactly(11), timeout=20.0)
                tag_type = tag_hdr[0]
                data_size = (tag_hdr[1] << 16) | (tag_hdr[2] << 8) | tag_hdr[3]
                ts_ms = (
                    (tag_hdr[7] << 24)
                    | (tag_hdr[4] << 16)
                    | (tag_hdr[5] << 8)
                    | tag_hdr[6]
                )
                body_and_prev = await asyncio.wait_for(
                    proc.stdout.readexactly(data_size + 4), timeout=20.0
                )
                data = body_and_prev[:-4]

                if writer.is_closing():
                    raise ConnectionResetError("FLV ingest socket closed by Protect")

                if tag_type == _FLV_SCRIPT:
                    fixed = _rewrite_metadata_stream_name(data, self.stream_name)
                    tag_wire = build_flv_tag(_FLV_SCRIPT, fixed, ts_ms)
                    writer.write(tag_wire)
                    await writer.drain()
                    self.bytes_sent += len(tag_wire)
                    continue

                if tag_type == _FLV_VIDEO and data_size >= 2 and data[0] == 0x17 and data[1] == 0x00:
                    fixed_avc = normalize_avc_sequence_header(data)
                    tag_wire = build_flv_tag(_FLV_VIDEO, fixed_avc, ts_ms)
                    writer.write(tag_wire)
                    await writer.drain()
                    self.bytes_sent += len(tag_wire)
                    continue

                now_mono = time.monotonic()
                is_keyframe = tag_type == _FLV_VIDEO and data_size > 0 and ((data[0] >> 4) == 1)
                if not sent_clock_sync or (is_keyframe and now_mono - last_sync_mono >= 2.0):
                    wall_ms = int(time.time() * 1000) + self._clock_offset_ms()
                    sync_wire = build_clock_sync_tag(ts_ms, wall_ms)
                    writer.write(sync_wire)
                    self.bytes_sent += len(sync_wire)
                    self.last_stream_clock_ms = ts_ms
                    self.last_wall_clock_ms = wall_ms
                    sent_clock_sync = True
                    last_sync_mono = now_mono

                trailer = build_extended_trailer(ts_ms)
                writer.write(tag_hdr)
                writer.write(body_and_prev)
                writer.write(trailer)
                self.bytes_sent += 11 + len(body_and_prev) + len(trailer)
                if tag_type in (_FLV_VIDEO, _FLV_AUDIO):
                    self.last_stream_clock_ms = ts_ms
                    self.last_wall_clock_ms = int(time.time() * 1000) + self._clock_offset_ms()

                # Flush periodically without awaiting every single small audio packet
                if writer.transport.get_write_buffer_size() >= 65536 or is_keyframe:
                    await writer.drain()
        finally:
            stderr_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await stderr_task
            await terminate_process(proc)
            self._proc = None
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    async def _drain_stderr(self, proc: asyncio.subprocess.Process) -> None:
        if proc.stderr is None:
            return
        while True:
            line = await proc.stderr.readline()
            if not line:
                return
            text = redact_credentials(line.decode("utf-8", errors="replace").strip())
            if text:
                LOG.debug("ffmpeg[%s]: %s", self.device_id, text[:240])
