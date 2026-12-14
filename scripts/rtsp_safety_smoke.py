#!/usr/bin/env python3
"""Isolated protocol-level RTSP safety qualification for the built AIO image."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import re
import shutil
import socket
import socketserver
import struct
import subprocess
import tempfile
import threading
import time
from pathlib import Path

import keystone.aiport as aiport_module
from keystone.aiport import AiPortService, PairedCameraState
from keystone.aiport_flv import FlvStreamRelay
from keystone.aiport_profile_probe import probe_paired_relay, verify_rtsp_profile_transport
from keystone.config import Config
from keystone.ffmpeg_security import profile_media_environment, verify_profile_media_tools
from keystone.onvif_substream import OnvifProfile, OnvifProfileStream

_FIXTURE_USER = "synthetic-user"
_FIXTURE_PASSWORD = "synthetic-password"
_KEYFRAME_COUNT = 5
_FRAME_NALS: list[bytes] = []


def _frame_nals(ffmpeg: str) -> list[bytes]:
    result = subprocess.run(
        [
            ffmpeg,
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=red:s=64x64:r=1",
            "-frames:v",
            "1",
            "-an",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-tune",
            "zerolatency",
            "-x264-params",
            "keyint=1:repeat-headers=1",
            "-f",
            "h264",
            "pipe:1",
        ],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=15,
        env=profile_media_environment(),
    ).stdout
    starts: list[tuple[int, int]] = []
    index = 0
    while index < len(result) - 3:
        if result[index : index + 4] == b"\x00\x00\x00\x01":
            starts.append((index, 4))
            index += 4
        elif result[index : index + 3] == b"\x00\x00\x01":
            starts.append((index, 3))
            index += 3
        else:
            index += 1
    nals = [
        result[start + size : starts[pos + 1][0] if pos + 1 < len(starts) else len(result)]
        for pos, (start, size) in enumerate(starts)
    ]
    nals = [nal.rstrip(b"\x00") for nal in nals if nal]
    if not any(nal[0] & 0x1F == 7 for nal in nals):
        raise RuntimeError("synthetic encoder did not produce an SPS")
    if not any(nal[0] & 0x1F == 8 for nal in nals):
        raise RuntimeError("synthetic encoder did not produce a PPS")
    if not any(nal[0] & 0x1F == 5 for nal in nals):
        raise RuntimeError("synthetic encoder did not produce an IDR frame")
    return nals


def _hevc_frame_nals(ffmpeg: str) -> list[bytes]:
    result = subprocess.run(
        [
            ffmpeg,
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=blue:s=640x360:r=1",
            "-frames:v",
            "1",
            "-an",
            "-c:v",
            "libx265",
            "-preset",
            "ultrafast",
            "-x265-params",
            "keyint=1:repeat-headers=1",
            "-f",
            "hevc",
            "pipe:1",
        ],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=15,
        env=profile_media_environment(),
    ).stdout
    starts: list[tuple[int, int]] = []
    index = 0
    while index < len(result) - 3:
        if result[index : index + 4] == b"\x00\x00\x00\x01":
            starts.append((index, 4))
            index += 4
        elif result[index : index + 3] == b"\x00\x00\x01":
            starts.append((index, 3))
            index += 3
        else:
            index += 1
    nals = [
        result[start + size : starts[pos + 1][0] if pos + 1 < len(starts) else len(result)]
        for pos, (start, size) in enumerate(starts)
    ]
    nals = [nal.rstrip(b"\x00") for nal in nals if len(nal) >= 2]
    nal_types = {(nal[0] >> 1) & 0x3F for nal in nals}
    if not {32, 33, 34}.issubset(nal_types) or not nal_types.intersection(range(16, 22)):
        raise RuntimeError("synthetic HEVC encoder did not produce VPS/SPS/PPS/IDR data")
    return nals


def _rtp_payloads(nal: bytes, *, codec: str) -> list[bytes]:
    if len(nal) <= 1100:
        return [nal]
    if codec == "hevc":
        indicator = bytes(((nal[0] & 0x81) | (49 << 1), nal[1]))
        nal_type = (nal[0] >> 1) & 0x3F
        body = nal[2:]
        payloads = []
        for offset in range(0, len(body), 1097):
            fragment = body[offset : offset + 1097]
            start = 0x80 if offset == 0 else 0
            end = 0x40 if offset + len(fragment) >= len(body) else 0
            payloads.append(indicator + bytes((start | end | nal_type,)) + fragment)
        return payloads
    nal_header = nal[0]
    indicator = (nal_header & 0xE0) | 28
    nal_type = nal_header & 0x1F
    payloads = []
    body = nal[1:]
    for offset in range(0, len(body), 1098):
        fragment = body[offset : offset + 1098]
        start = 0x80 if offset == 0 else 0
        end = 0x40 if offset + len(fragment) >= len(body) else 0
        payloads.append(bytes((indicator, start | end | nal_type)) + fragment)
    return payloads


def _rtp_packets(
    nals: list[bytes], *, frame_count: int = _KEYFRAME_COUNT, codec: str = "h264"
) -> list[bytes]:
    packets: list[bytes] = []
    sequence = 1
    for frame_index in range(frame_count):
        frame_payloads = [payload for nal in nals for payload in _rtp_payloads(nal, codec=codec)]
        for index, payload in enumerate(frame_payloads):
            marker = 0x80 if index == len(frame_payloads) - 1 else 0
            rtp_header = struct.pack(
                "!BBHII", 0x80, marker | 96, sequence, frame_index * 90000, 0x4B53544E
            )
            rtp = rtp_header + payload
            packets.append(b"$\x00" + struct.pack("!H", len(rtp)) + rtp)
            sequence = (sequence + 1) & 0xFFFF
    return packets


class _CanaryHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        canary: _Canary = self.server.fixture  # type: ignore[attr-defined]
        canary.tcp_connections += 1
        self.request.settimeout(0.4)
        with contextlib.suppress(TimeoutError, OSError):
            request = self.request.recv(8192)
            if request:
                canary.tcp_requests += 1
                canary.credentials_seen |= b"Authorization:" in request


class _Canary(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _CanaryHandler)
        self.fixture = self
        self.tcp_connections = 0
        self.tcp_requests = 0
        self.credentials_seen = False
        self.port = int(self.server_address[1])
        self.udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.udp.bind(("127.0.0.1", self.port))
        self.udp.settimeout(0.1)
        self.udp_packets = 0
        self._udp_stop = threading.Event()
        self._tcp_thread = threading.Thread(target=self.serve_forever, daemon=True)
        self._udp_thread = threading.Thread(target=self._read_udp, daemon=True)
        self._tcp_thread.start()
        self._udp_thread.start()

    def _read_udp(self) -> None:
        while not self._udp_stop.is_set():
            try:
                self.udp.recvfrom(65535)
                self.udp_packets += 1
            except TimeoutError:
                continue
            except OSError:
                return

    def close(self) -> None:
        self._udp_stop.set()
        self.shutdown()
        self.server_close()
        self.udp.close()
        self._tcp_thread.join(timeout=1)
        self._udp_thread.join(timeout=1)

    def assert_unused(self) -> None:
        if self.tcp_connections or self.tcp_requests or self.udp_packets or self.credentials_seen:
            raise AssertionError("RTSP safety canary received an unexpected network action")


class _RTSPHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        fixture: _RTSPFixture = self.server.fixture  # type: ignore[attr-defined]
        fixture.connections += 1
        self.request.settimeout(2.0)
        buffer = bytearray()
        authenticated = False
        while True:
            while b"\r\n\r\n" not in buffer:
                try:
                    chunk = self.request.recv(8192)
                except (TimeoutError, OSError):
                    return
                if not chunk:
                    return
                buffer.extend(chunk)
                if len(buffer) > 65536:
                    return
            end = buffer.index(b"\r\n\r\n") + 4
            raw, remainder = bytes(buffer[:end]), buffer[end:]
            buffer = bytearray(remainder)
            lines = raw.decode("latin-1").split("\r\n")
            request_line = lines[0].split(" ", 2)
            if len(request_line) != 3:
                return
            method, uri, _ = request_line
            fixture.methods.append(method)
            headers = {}
            for line in lines[1:]:
                if ":" in line:
                    key, value = line.split(":", 1)
                    headers[key.lower().strip()] = value.strip()
            fixture.requests += 1

            if fixture.require_auth and not authenticated:
                auth = headers.get("authorization", "")
                if not auth.startswith("Digest ") or f'username="{_FIXTURE_USER}"' not in auth:
                    self._reply(headers, 401, "Unauthorized", extra=(
                        'WWW-Authenticate: Digest realm="keystone-local-fixture", '
                        'nonce="local-fixture-nonce", qop="auth"\r\n'
                    ))
                    continue
                authenticated = True

            if fixture.mode in {"redirect", "loop"}:
                target = fixture.redirect_target if fixture.mode == "redirect" else fixture.url
                fixture.redirect_responses += 1
                self._reply(headers, 302, "Moved Temporarily", extra=f"Location: {target}\r\n")
                return

            if method == "OPTIONS":
                self._reply(headers, 200, "OK", extra="Public: OPTIONS, DESCRIBE, SETUP, PLAY, TEARDOWN\r\n")
            elif method == "DESCRIBE":
                if fixture.mode == "sdp-control":
                    control = f"rtsp://127.0.0.1:{fixture.canary.port}/foreign/control"
                    media_port = fixture.canary.port
                else:
                    control = "trackID=0"
                    media_port = 9
                sdp = (
                    "v=0\r\n"
                    "o=- 0 0 IN IP4 127.0.0.1\r\n"
                    "s=Keystone isolated RTSP fixture\r\n"
                    "c=IN IP4 127.0.0.1\r\n"
                    "t=0 0\r\n"
                    f"m=video {media_port} RTP/AVP 96\r\n"
                    f"a=rtpmap:96 {fixture.rtpmap}\r\n"
                    f"{fixture.fmtp}"
                    f"a=control:{control}\r\n"
                ).encode()
                self._reply(
                    headers,
                    200,
                    "OK",
                    body=sdp,
                    extra=f"Content-Base: {fixture.base_url}/\r\nContent-Type: application/sdp\r\n",
                )
            elif method == "SETUP":
                transport = headers.get("transport", "RTP/AVP/TCP;unicast;interleaved=0-1")
                if "TCP" not in transport.upper():
                    fixture.non_tcp_setup = True
                self._reply(
                    headers,
                    200,
                    "OK",
                    extra=(
                        f"Transport: {transport}\r\n"
                        "Session: keystone-local-fixture\r\n"
                    ),
                )
            elif method == "PLAY":
                self._reply(headers, 200, "OK", extra="Session: keystone-local-fixture\r\n")
                if fixture.mode == "normal":
                    try:
                        sequence = 1
                        timestamp = 0
                        stop_at = time.monotonic() + fixture.playback_duration
                        while time.monotonic() < stop_at:
                            for packet in fixture.frame_packets:
                                repeated = bytearray(packet)
                                struct.pack_into("!H", repeated, 6, sequence)
                                struct.pack_into("!I", repeated, 8, timestamp)
                                self.request.sendall(repeated)
                                fixture.rtp_packets_sent += 1
                                sequence = (sequence + 1) & 0xFFFF
                            timestamp = (
                                timestamp + round(fixture.frame_interval * 90000)
                            ) & 0xFFFFFFFF
                            time.sleep(fixture.frame_interval)
                    except OSError:
                        pass
                return
            elif method == "TEARDOWN":
                self._reply(headers, 200, "OK")
                return
            else:
                self._reply(headers, 501, "Not Implemented")

    def _reply(
        self,
        headers: dict[str, str],
        code: int,
        phrase: str,
        *,
        body: bytes = b"",
        extra: str = "",
    ) -> None:
        cseq = headers.get("cseq", "1")
        response = (
            f"RTSP/1.0 {code} {phrase}\r\nCSeq: {cseq}\r\n"
            f"{extra}Content-Length: {len(body)}\r\n\r\n"
        ).encode("latin-1") + body
        self.request.sendall(response)


class _RTSPServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


class _RTSPFixture:
    def __init__(
        self,
        mode: str,
        nals: list[bytes],
        canary: _Canary,
        *,
        codec: str = "h264",
        frame_interval: float = 1 / 30,
        playback_duration: float = 10.0,
    ) -> None:
        self.mode = mode
        self.canary = canary
        self.require_auth = True
        self.requests = 0
        self.methods: list[str] = []
        self.connections = 0
        self.redirect_responses = 0
        self.rtp_packets_sent = 0
        self.non_tcp_setup = False
        self.frame_interval = frame_interval
        self.playback_duration = playback_duration
        self.packets = _rtp_packets(nals, codec=codec)
        self.frame_packets = _rtp_packets(nals, frame_count=1, codec=codec)
        if codec == "hevc":
            vps = next(nal for nal in nals if (nal[0] >> 1) & 0x3F == 32)
            sps = next(nal for nal in nals if (nal[0] >> 1) & 0x3F == 33)
            pps = next(nal for nal in nals if (nal[0] >> 1) & 0x3F == 34)
            self.rtpmap = "H265/90000"
            self.fmtp = (
                "a=fmtp:96 "
                f"sprop-vps={base64.b64encode(vps).decode()};"
                f"sprop-sps={base64.b64encode(sps).decode()};"
                f"sprop-pps={base64.b64encode(pps).decode()}\r\n"
            )
        else:
            sps = next(nal for nal in nals if nal[0] & 0x1F == 7)
            pps = next(nal for nal in nals if nal[0] & 0x1F == 8)
            self.rtpmap = "H264/90000"
            self.fmtp = (
                "a=fmtp:96 packetization-mode=1;"
                f"sprop-parameter-sets={base64.b64encode(sps).decode()},"
                f"{base64.b64encode(pps).decode()}\r\n"
            )
        self.server = _RTSPServer(("127.0.0.1", 0), _RTSPHandler)
        self.server.fixture = self  # type: ignore[attr-defined]
        self.port = int(self.server.server_address[1])
        self.base_url = f"rtsp://127.0.0.1:{self.port}/fixture"
        self.url = f"rtsp://{_FIXTURE_USER}:{_FIXTURE_PASSWORD}@127.0.0.1:{self.port}/fixture"
        self.redirect_target = f"rtsp://127.0.0.1:{canary.port}/redirect-target"
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=1)


def _direct_ffmpeg_redirect_test(ffmpeg: str, url: str) -> None:
    command = [
        ffmpeg,
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-protocol_whitelist",
        "rtsp,tcp,tls",
        "-rtsp_transport",
        "tcp",
        "-timeout",
        "2000000",
        "-i",
        url,
        "-frames:v",
        "1",
        "-f",
        "null",
        "-",
    ]
    result = subprocess.run(
        command,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=4,
        env=profile_media_environment(),
        check=False,
    )
    if result.returncode == 0:
        raise AssertionError("FFmpeg accepted an RTSP redirect")


async def _assert_redirect_blocked(ffmpeg: str, ffprobe: str, *, loop: bool = False) -> None:
    canary = _Canary()
    fixture = _RTSPFixture("loop" if loop else "redirect", _FRAME_NALS, canary)
    try:
        started = time.monotonic()
        connections_before = fixture.connections
        redirects_before = fixture.redirect_responses
        report = await verify_rtsp_profile_transport(
            ffprobe, ffmpeg, fixture.url, transport="tcp", timeout=4.0
        )
        elapsed = time.monotonic() - started
        if report.get("status") != "incompatible" or not report.get("redirectRejected"):
            raise AssertionError("FFprobe did not reject an RTSP redirect")
        if elapsed > 3.5:
            raise AssertionError("RTSP redirect loop did not terminate within the safety budget")
        if fixture.connections - connections_before != 1:
            raise AssertionError("FFprobe opened more than one RTSP session for one redirect")
        if fixture.redirect_responses - redirects_before != 1:
            raise AssertionError("FFprobe did not stop at the first RTSP redirect")
        canary.assert_unused()

        connections_before = fixture.connections
        redirects_before = fixture.redirect_responses
        _direct_ffmpeg_redirect_test(ffmpeg, fixture.url)
        if fixture.connections - connections_before != 1:
            raise AssertionError("FFmpeg opened more than one RTSP session for one redirect")
        if fixture.redirect_responses - redirects_before != 1:
            raise AssertionError("FFmpeg did not stop at the first RTSP redirect")
        canary.assert_unused()

        connections_before = fixture.connections
        redirects_before = fixture.redirect_responses
        relay = FlvStreamRelay(
            ffmpeg_path=ffmpeg,
            device_id="SYNTHETIC-RTSP-SAFETY",
            rtsp_url=fixture.url,
            include_audio=False,
            hardened_profile=True,
            max_consecutive_failures=1,
            local_consumers_wanted=lambda: True,
        )
        relay.start()
        try:
            deadline = asyncio.get_running_loop().time() + 3.0
            while not relay.unavailable and asyncio.get_running_loop().time() < deadline:
                await asyncio.sleep(0.02)
            if not relay.unavailable:
                raise AssertionError("continuous analyzer reader did not fail closed on redirect")
        finally:
            await relay.stop()
        if fixture.connections - connections_before != 1:
            raise AssertionError("continuous analyzer reader opened more than one RTSP session")
        if fixture.redirect_responses - redirects_before != 1:
            raise AssertionError("continuous analyzer reader did not stop at the first redirect")
        canary.assert_unused()
    finally:
        fixture.close()
        canary.close()


async def _assert_sdp_target_blocked(ffmpeg: str, ffprobe: str) -> None:
    canary = _Canary()
    fixture = _RTSPFixture("sdp-control", _FRAME_NALS, canary)
    try:
        report = await verify_rtsp_profile_transport(
            ffprobe, ffmpeg, fixture.url, transport="tcp", timeout=4.0
        )
        if report.get("status") != "incompatible" or not report.get("redirectRejected"):
            raise AssertionError("cross-origin SDP control target was not rejected")
        if fixture.requests < 2:
            raise AssertionError("source did not complete RTSP OPTIONS and DESCRIBE")
        if fixture.non_tcp_setup:
            raise AssertionError("RTSP client attempted a non-TCP media transport")
        canary.assert_unused()
    finally:
        fixture.close()
        canary.close()


async def _assert_same_source_playable(ffmpeg: str, ffprobe: str) -> None:
    canary = _Canary()
    fixture = _RTSPFixture("normal", _FRAME_NALS, canary)
    try:
        report = await verify_rtsp_profile_transport(
            ffprobe, ffmpeg, fixture.url, transport="tcp", timeout=10.0
        )
        if (
            report.get("status") != "playable"
            or not report.get("rtspNegotiated")
            or not report.get("mediaPackets")
            or not report.get("keyFrameObserved")
            or report.get("decodedFrames", 0) < 1
        ):
            trace = _trace_probe_variants(ffprobe, fixture.url)
            decode_trace = _trace_decode_failure(ffmpeg, fixture.url)
            raise AssertionError(
                "same-source synthetic RTSP stream did not decode: "
                f"probe={report!r}, methods={fixture.methods!r}, "
                f"rtp_packets_sent={fixture.rtp_packets_sent}, "
                f"connections={fixture.connections}, non_tcp_setup={fixture.non_tcp_setup}, "
                f"ffprobe_trace={trace!r}, ffmpeg_decode_trace={decode_trace!r}"
            )
        if fixture.non_tcp_setup:
            raise AssertionError("RTSP client attempted a non-TCP media transport")
        if not fixture.requests:
            raise AssertionError("RTSP client made no source request")
        canary.assert_unused()

        relay = FlvStreamRelay(
            ffmpeg_path=ffmpeg,
            device_id="SYNTHETIC-RTSP-PLAYABLE",
            rtsp_url=fixture.url,
            include_audio=False,
            hardened_profile=True,
            max_consecutive_failures=1,
            local_consumers_wanted=lambda: True,
        )
        relay.start()
        try:
            observed = await probe_paired_relay(ffprobe, relay, timeout=7.0)
            if not observed or not observed.get("decodedFrames"):
                raise AssertionError("independent analyzer relay did not decode the same-source stream")
        finally:
            await relay.stop()
        canary.assert_unused()
    finally:
        fixture.close()
        canary.close()


async def _assert_low_fps_hevc_profile_activation(ffmpeg: str, ffprobe: str) -> None:
    canary = _Canary()
    fixture = _RTSPFixture(
        "normal",
        _hevc_frame_nals(ffmpeg),
        canary,
        codec="hevc",
        frame_interval=1.25,
        playback_duration=18.0,
    )
    state_dir = Path(tempfile.mkdtemp(prefix="keystone-rtsp-activation-"))
    original_discovery = aiport_module.discover_onvif_profiles
    camera_id = "SYNTHETIC_HEVC_PROFILE"
    paired_profile = OnvifProfile(
        "synthetic-main",
        "H264",
        2560,
        1440,
        25,
        8192,
        "synthetic-source",
        source_config_token="synthetic-source-config",
        source_bounds=(0, 0, 2560, 1440),
    )
    minor_profile = OnvifProfile(
        "synthetic-minor",
        "H264",
        640,
        360,
        1,
        512,
        "synthetic-source",
        source_config_token="synthetic-source-config",
        source_bounds=(0, 0, 2560, 1440),
    )
    paired_url = f"{fixture.base_url}/main"
    candidate_url = f"{fixture.url}/minor"
    config = Config(state_dir=state_dir)
    config.aiport.enabled = True
    config.ffmpeg_path = ffmpeg
    config.resolve_defaults()
    service = AiPortService(
        config,
        expected_fingerprint="0" * 64,
        detector=type(
            "SyntheticDetector",
            (),
            {
                "provider": "CPUExecutionProvider",
                "status": lambda _self: {},
                "detect": lambda _self, *_args, **_kwargs: asyncio.sleep(0, result=[]),
            },
        )(),
    )
    camera = PairedCameraState(
        device_id=camera_id,
        stream_url=paired_url,
        width=2560,
        height=1440,
        fps=25,
    )
    camera.enabled_types = set()
    service._cameras[camera_id] = camera

    async def discover(_stream_url: str) -> list[OnvifProfileStream]:
        return [
            OnvifProfileStream(paired_profile, paired_url, matches_paired_stream=True),
            OnvifProfileStream(minor_profile, candidate_url, matches_paired_stream=False),
        ]

    aiport_module.discover_onvif_profiles = discover
    try:
        if not await service.refresh_onvif_profiles(camera_id):
            raise AssertionError("synthetic ONVIF profile discovery did not complete")
        discovered = next(
            option for option in camera.profile_catalog
            if option.profile.token == minor_profile.token
        )
        observed = discovered.observed or {}
        if (
            discovered.playback is None
            or discovered.playback.get("status") != "playable"
            or observed.get("codec") != "hevc"
            or observed.get("width") != 640
            or observed.get("height") != 360
            or not isinstance(observed.get("fps"), float)
            or not 0.6 <= observed["fps"] <= 1.0
            or discovered.view_compatible is not True
        ):
            raise AssertionError("low-FPS HEVC profile did not pass media and view verification")

        result = await service.update_analysis_profile(
            {"deviceId": camera_id, "profileToken": minor_profile.token}
        )
        deadline = asyncio.get_running_loop().time() + 12.0
        while (
            camera.analysis_reader_current_run_frames < 1
            and asyncio.get_running_loop().time() < deadline
        ):
            await asyncio.sleep(0.1)
        if (
            result.get("active") is not True
            or camera.analysis_mode != "profile"
            or camera.analysis_generation != camera.analysis_reader_analysis_generation
            or camera.analysis_reader_input_mode != "direct_rtsp"
            or camera.analysis_reader_current_run_frames < 1
            or camera.analysis_relay is not None
        ):
            raise AssertionError("verified HEVC profile did not activate through the direct RTSP reader")
        print(
            "RTSP_HEVC_PROFILE_ACTIVATION_OK "
            + json.dumps(
                {
                    "declaredCodec": minor_profile.encoding,
                    "observedCodec": observed.get("codec"),
                    "observedWidth": observed.get("width"),
                    "observedHeight": observed.get("height"),
                    "observedFps": observed.get("fps"),
                    "decodedFrames": discovered.playback.get("decodedFrames"),
                    "analysisMode": camera.analysis_mode,
                    "readerInputMode": camera.analysis_reader_input_mode,
                    "analysisGeneration": camera.analysis_generation,
                    "readerAnalysisGeneration": camera.analysis_reader_analysis_generation,
                    "readerFrames": camera.analysis_reader_current_run_frames,
                }
            ),
            flush=True,
        )
    finally:
        await service._stop_camera_pipelines(camera)
        aiport_module.discover_onvif_profiles = original_discovery
        fixture.close()
        canary.close()
        shutil.rmtree(state_dir, ignore_errors=True)


def _trace_probe_variants(ffprobe: str, url: str) -> list[dict[str, object]]:
    """Compare ffprobe flags while reporting counts only, never trace text or source URL."""
    variants = [
        ("minimal", [], "%+3", "packet=size", "trace"),
        ("select_video", ["-select_streams", "v:0"], "%+3", "packet=size", "trace"),
        (
            "probe_limits",
            [
                "-max_alloc",
                "67108864",
                "-threads",
                "1",
                "-probesize",
                "4000000",
                "-analyzeduration",
                "4000000",
            ],
            "%+3",
            "packet=size",
            "trace",
        ),
        (
            "show_frames",
            ["-show_streams", "-show_frames"],
            "%+3",
            "stream=codec_name,width,height:packet=pts_time,size:frame=key_frame,pict_type",
            "trace",
        ),
        ("longer_interval", [], "%+6", "packet=size", "trace"),
        (
            "full_application_flags",
            [
                "-max_alloc",
                "67108864",
                "-threads",
                "1",
                "-probesize",
                "4000000",
                "-analyzeduration",
                "4000000",
                "-select_streams",
                "v:0",
                "-show_streams",
                "-show_frames",
            ],
            "%+6",
            "stream=codec_name,width,height:packet=pts_time,size:frame=key_frame,pict_type",
            "info",
        ),
    ]
    results = []
    for name, flags, interval, entries, loglevel in variants:
        command = [
            ffprobe,
            "-hide_banner",
            "-loglevel",
            loglevel,
            "-protocol_whitelist",
            "rtsp,tcp,tls",
            "-rtsp_transport",
            "tcp",
            "-rw_timeout",
            "3000000",
            *flags,
            "-read_intervals",
            interval,
            "-show_packets",
            "-show_entries",
            entries,
            "-of",
            "json",
            url,
        ]
        try:
            completed = subprocess.run(
                command,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=4,
                env=profile_media_environment(),
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            results.append({"variant": name, "status": "unavailable"})
            continue
        reads = [
            int(match.group(1))
            for match in re.finditer(rb"\bid=(\d+)\s+len=\d+", completed.stderr)
        ]
        try:
            payload = json.loads(completed.stdout)
        except (UnicodeDecodeError, json.JSONDecodeError):
            payload = None
        packets = payload.get("packets") if isinstance(payload, dict) else None
        stderr_lines = completed.stderr.lower().splitlines()
        h264_errors = sum(
            b"h264" in line and any(word in line for word in (b"error", b"invalid", b"empty"))
            for line in stderr_lines
        )
        rtp_errors = sum(
            b"rtp" in line
            and any(word in line for word in (b"error", b"invalid", b"missing", b"bad"))
            for line in stderr_lines
        )
        results.append(
            {
                "variant": name,
                "status": "completed" if completed.returncode == 0 else "failed",
                "interleavedReads": len(reads),
                "channels": sorted(set(reads)),
                "demuxedPackets": len(packets) if isinstance(packets, list) else None,
                "h264ErrorLines": h264_errors,
                "rtpErrorLines": rtp_errors,
            }
        )
    return results


def _trace_decode_failure(ffmpeg: str, url: str) -> dict[str, object]:
    """Report only bounded, non-sensitive categories from an FFmpeg decode retry."""
    command = [
        ffmpeg,
        "-nostdin",
        "-hide_banner",
        "-v",
        "info",
        "-protocol_whitelist",
        "rtsp,tcp,tls",
        "-max_alloc",
        "67108864",
        "-rtsp_transport",
        "tcp",
        "-timeout",
        "2000000",
        "-threads",
        "1",
        "-progress",
        "pipe:1",
        "-nostats",
        "-i",
        url,
        "-map",
        "0:v:0",
        "-frames:v",
        "1",
        "-f",
        "null",
        "-",
    ]
    timed_out = False
    try:
        completed = subprocess.run(
            command,
            capture_output=True,
            timeout=5,
            check=False,
            env=profile_media_environment(),
        )
        return_code = completed.returncode
        stdout = completed.stdout.decode("utf-8", errors="ignore").lower()
        stderr = completed.stderr.decode("utf-8", errors="ignore").lower()
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        return_code = None
        stdout = (exc.stdout or b"").decode("utf-8", errors="ignore").lower()
        stderr = (exc.stderr or b"").decode("utf-8", errors="ignore").lower()

    marker_patterns = {
        "generic_error": r"\berror\b",
        "rtsp": r"\brtsp\b",
        "rtp": r"\brtp\b",
        "h264": r"\bh264\b",
        "decoder": r"\bdecoder\b",
        "invalid": r"\binvalid\b",
        "timeout": r"\b(?:timeout|timed out)\b",
        "authentication": r"\b(?:unauthorized|forbidden|authentication)\b",
        "option": r"\b(?:option not found|unrecognized option)\b",
        "stream_end": r"\b(?:end of file|eof|server returned)\b",
        "input_output": r"\binput/output error\b",
        "not_found": r"\bnot found\b",
    }
    allowed_options = {
        "protocol_whitelist",
        "max_alloc",
        "rtsp_transport",
        "rw_timeout",
        "timeout",
        "threads",
        "progress",
        "nostats",
        "i",
        "map",
        "frames:v",
        "f",
    }
    option_match = re.search(
        r"\b(?:option\s+['\"]?(-?[a-z0-9_:-]+)['\"]?\s+not found|"
        r"unrecognized option\s+['\"]?(-?[a-z0-9_:-]+))",
        stderr,
    )
    rejected_option = next(
        (
            option.lstrip("-")
            for option in option_match.groups()
            if option and option.lstrip("-") in allowed_options
        ),
        None,
    ) if option_match else None
    return {
        "timedOut": timed_out,
        "exitCode": return_code,
        "reportedFrame": bool(re.search(r"\bframe=([1-9][0-9]*)\b", stdout)),
        "rejectedOption": rejected_option,
        "stderrMarkers": [
            marker for marker, pattern in marker_patterns.items() if re.search(pattern, stderr)
        ],
        "h264DecodeError": any(
            marker in stderr
            for marker in (
                "error while decoding",
                "decode_slice_header",
                "non-existing pps",
                "no frame!",
            )
        ),
        "invalidMediaData": "invalid data found" in stderr,
        "rtpTransportError": any(
            marker in stderr
            for marker in ("rtp:", "connection refused", "connection reset", "end of file")
        ),
        "redirectPolicyTriggered": "rejecting rtsp redirect" in stderr,
    }


async def main() -> None:
    manifest = verify_profile_media_tools("/usr/bin/ffmpeg", ffprobe_path="/usr/bin/ffprobe")
    if manifest.get("rtsp_redirect_policy") != "reject":
        raise AssertionError("AIO FFmpeg manifest does not require redirect rejection")
    global _FRAME_NALS
    _FRAME_NALS = _frame_nals("/usr/bin/ffmpeg")
    await _assert_same_source_playable("/usr/bin/ffmpeg", "/usr/bin/ffprobe")
    await _assert_low_fps_hevc_profile_activation("/usr/bin/ffmpeg", "/usr/bin/ffprobe")
    await _assert_redirect_blocked("/usr/bin/ffmpeg", "/usr/bin/ffprobe")
    await _assert_redirect_blocked("/usr/bin/ffmpeg", "/usr/bin/ffprobe", loop=True)
    await _assert_sdp_target_blocked("/usr/bin/ffmpeg", "/usr/bin/ffprobe")
    print("RTSP_SAFETY_REGRESSION_OK", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
