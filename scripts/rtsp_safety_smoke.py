#!/usr/bin/env python3
"""Isolated protocol-level RTSP safety qualification for the built AIO image."""

from __future__ import annotations

import argparse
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

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import keystone.aiport as aiport_module
from keystone.aiport import AiPortService, PairedCameraState
from keystone.aiport_detector import SmartDetectTracker
from keystone.aiport_flv import FlvStreamRelay
from keystone.aiport_package import PackageCameraState
from keystone.aiport_profile_probe import probe_paired_relay, verify_rtsp_profile_transport
from keystone.config import Config
from keystone.ffmpeg_security import profile_media_environment, verify_profile_media_tools
from keystone.lpr import LicensePlateRecognizer
from keystone.onvif_substream import OnvifProfile, OnvifProfileStream
from keystone.web_ui import create_status_app

_FIXTURE_USER = "synthetic-user"
_FIXTURE_PASSWORD = "synthetic-password"
_FIXTURE_DASHBOARD_PASSWORD = "synthetic-dashboard-password"
_KEYFRAME_COUNT = 5
_FRAME_NALS: list[bytes] = []


async def _open_authenticated_dashboard(
    service: AiPortService,
) -> tuple[TestClient, dict[str, str], dict[str, str]]:
    app = create_status_app(
        service.status,
        events_provider=list,
        activity_provider=list,
        allowed_clients=("127.0.0.1/32",),
        onvif_profile_refresh=service.refresh_onvif_profiles,
        analysis_profile_update=service.start_analysis_profile_update,
        analysis_profile_operation_status=service.get_analysis_profile_operation,
        management_password=_FIXTURE_DASHBOARD_PASSWORD,
        management_trusted_proxies=("127.0.0.1/32",),
    )
    client = TestClient(TestServer(app, host="127.0.0.1"))
    await client.start_server()
    origin = f"https://{client.make_url('/').raw_authority}"
    origin_headers = {"Origin": origin, "X-Forwarded-Proto": "https"}
    login = await client.post(
        "/api/management/session",
        json={"password": _FIXTURE_DASHBOARD_PASSWORD},
        headers=origin_headers,
    )
    if login.status != 200:
        await client.close()
        raise AssertionError("isolated management login failed")
    body = await login.json()
    csrf_headers = {**origin_headers, "X-CSRF-Token": body["csrfToken"]}
    cookies = {"keystone_management": login.cookies["keystone_management"].value}
    return client, csrf_headers, cookies


def _frame_nals(ffmpeg: str, *, size: str = "64x64") -> list[bytes]:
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
            f"color=c=red:s={size}:r=1",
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
        describe_path = ""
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
                describe_path = uri.split("?", 1)[0]
                if fixture.reject_new_profile_path and describe_path.endswith(fixture.reject_new_profile_path):
                    fixture.rejected_profile_requests += 1
                    self._reply(headers, 404, "Not Found")
                    return
                rtpmap, fmtp, _ = fixture.media_for_path(describe_path)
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
                    f"a=rtpmap:96 {rtpmap}\r\n"
                    f"{fmtp}"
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
                    if (
                        fixture.silent_profile_path is not None
                        and describe_path.endswith(fixture.silent_profile_path)
                    ):
                        stop_at = time.monotonic() + fixture.playback_duration
                        while time.monotonic() < stop_at:
                            try:
                                if not self.request.recv(1):
                                    return
                            except TimeoutError:
                                continue
                            except OSError:
                                return
                        return
                    try:
                        sequence = 1
                        timestamp = 0
                        if describe_path.endswith("/minor"):
                            while time.monotonic() < fixture.media_available_at:
                                time.sleep(min(0.05, fixture.media_available_at - time.monotonic()))
                        interval = (
                            fixture.primary_frame_interval
                            if not describe_path.endswith("/minor") and fixture.primary_frame_interval is not None
                            else fixture.frame_interval
                        )
                        stop_at = time.monotonic() + fixture.playback_duration
                        while time.monotonic() < stop_at:
                            for packet in fixture.media_for_path(describe_path)[2]:
                                repeated = bytearray(packet)
                                struct.pack_into("!H", repeated, 6, sequence)
                                struct.pack_into("!I", repeated, 8, timestamp)
                                self.request.sendall(repeated)
                                fixture.rtp_packets_sent += 1
                                sequence = (sequence + 1) & 0xFFFF
                            timestamp = (
                                timestamp + (fixture.timestamp_step if fixture.timestamp_step is not None
                                             else round(interval * 90000))
                            ) & 0xFFFFFFFF
                            time.sleep(interval)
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
        minor_media: tuple[str, list[bytes]] | None = None,
        frame_interval: float = 1 / 30,
        primary_frame_interval: float | None = None,
        playback_duration: float = 10.0,
        first_frame_delay: float = 0.0,
        timestamp_step: int | None = None,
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
        self.silent_profile_path: str | None = None
        self.reject_new_profile_path: str | None = None
        self.rejected_profile_requests = 0
        self.frame_interval = frame_interval
        self.primary_frame_interval = primary_frame_interval
        self.playback_duration = playback_duration
        self.timestamp_step = timestamp_step
        self.media_available_at = time.monotonic() + max(0.0, first_frame_delay)
        self.packets = _rtp_packets(nals, codec=codec)
        self.primary_media = self._media(codec, nals)
        self.minor_media = self._media(*minor_media) if minor_media else self.primary_media
        self.server = _RTSPServer(("127.0.0.1", 0), _RTSPHandler)
        self.server.fixture = self  # type: ignore[attr-defined]
        self.port = int(self.server.server_address[1])
        self.base_url = f"rtsp://127.0.0.1:{self.port}/fixture"
        self.url = f"rtsp://{_FIXTURE_USER}:{_FIXTURE_PASSWORD}@127.0.0.1:{self.port}/fixture"
        self.redirect_target = f"rtsp://127.0.0.1:{canary.port}/redirect-target"
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()

    @staticmethod
    def _media(codec: str, nals: list[bytes]) -> tuple[str, str, list[bytes]]:
        if codec == "hevc":
            vps = next(nal for nal in nals if (nal[0] >> 1) & 0x3F == 32)
            sps = next(nal for nal in nals if (nal[0] >> 1) & 0x3F == 33)
            pps = next(nal for nal in nals if (nal[0] >> 1) & 0x3F == 34)
            rtpmap = "H265/90000"
            fmtp = (
                "a=fmtp:96 "
                f"sprop-vps={base64.b64encode(vps).decode()};"
                f"sprop-sps={base64.b64encode(sps).decode()};"
                f"sprop-pps={base64.b64encode(pps).decode()}\r\n"
            )
        else:
            sps = next(nal for nal in nals if nal[0] & 0x1F == 7)
            pps = next(nal for nal in nals if nal[0] & 0x1F == 8)
            rtpmap = "H264/90000"
            fmtp = (
                "a=fmtp:96 packetization-mode=1;"
                f"sprop-parameter-sets={base64.b64encode(sps).decode()},"
                f"{base64.b64encode(pps).decode()}\r\n"
            )
        return rtpmap, fmtp, _rtp_packets(nals, frame_count=1, codec=codec)

    def media_for_path(self, path: str) -> tuple[str, str, list[bytes]]:
        return self.minor_media if path.endswith("/minor") else self.primary_media

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=1)


class _OnvifFixture:
    """A local SOAP endpoint that discovers real synthetic RTSP media profiles."""

    def __init__(self, rtsp_port: int) -> None:
        self.rtsp_port = rtsp_port
        self.runner: web.AppRunner | None = None
        self.port = 0
        self.requests = 0

    async def start(self) -> None:
        app = web.Application()
        app.router.add_post("/onvif/device_service", self.handle)
        app.router.add_post("/onvif/media", self.handle)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        assert site._server is not None
        self.port = int(site._server.sockets[0].getsockname()[1])

    async def close(self) -> None:
        if self.runner is not None:
            await self.runner.cleanup()

    async def handle(self, request: web.Request) -> web.Response:
        self.requests += 1
        body = await request.text()
        if "GetServices" in body or "GetCapabilities" in body:
            response = (
                '<Envelope><GetServicesResponse><Service>'
                '<Namespace>http://www.onvif.org/ver10/media/wsdl</Namespace>'
                f'<XAddr>http://127.0.0.1:{self.port}/onvif/media</XAddr>'
                '</Service></GetServicesResponse></Envelope>'
            )
        elif "GetProfiles" in body:
            profiles = []
            for token, name, width, height in (
                ("synthetic-main", "Synthetic main", 2560, 1440),
                ("synthetic-minor", "Synthetic minor", 640, 360),
            ):
                profiles.append(
                    f'<Profiles token="{token}"><Name>{name}</Name>'
                    '<VideoSourceConfiguration token="synthetic-source-config">'
                    '<SourceToken>synthetic-source</SourceToken>'
                    '<Bounds x="0" y="0" width="2560" height="1440"/>'
                    '</VideoSourceConfiguration><VideoEncoderConfiguration>'
                    '<Encoding>H264</Encoding><Resolution>'
                    f'<Width>{width}</Width><Height>{height}</Height>'
                    '</Resolution><RateControl><FrameRateLimit>1</FrameRateLimit>'
                    '<BitrateLimit>512</BitrateLimit></RateControl>'
                    '</VideoEncoderConfiguration></Profiles>'
                )
            response = '<Envelope><GetProfilesResponse>' + "".join(profiles) + '</GetProfilesResponse></Envelope>'
        elif "GetStreamUri" in body:
            token = "synthetic-minor" if "synthetic-minor" in body else "synthetic-main"
            path = "minor" if token.endswith("minor") else "main"
            response = (
                '<Envelope><GetStreamUriResponse><MediaUri><Uri>'
                f'rtsp://127.0.0.1:{self.rtsp_port}/fixture/{path}'
                '</Uri></MediaUri></GetStreamUriResponse></Envelope>'
            )
        else:
            return web.Response(status=500)
        return web.Response(text=response, content_type="application/soap+xml")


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


async def _assert_profile_activation(
    ffmpeg: str,
    ffprobe: str,
    *,
    codec: str,
    minor_codec: str | None = None,
    models_dir: Path | None = None,
) -> None:
    minor_codec = minor_codec or codec
    canary = _Canary()
    nals = _hevc_frame_nals(ffmpeg) if codec == "hevc" else _frame_nals(ffmpeg, size="640x360")
    minor_nals = (
        _hevc_frame_nals(ffmpeg) if minor_codec == "hevc" else _frame_nals(ffmpeg, size="640x360")
    ) if minor_codec != codec else nals
    if codec == minor_codec == "h264":
        # The paired profile declares 2560x1440. Exercise the fallback with
        # a real matching input while keeping the independent stream at 640x360.
        minor_nals = nals
        nals = _frame_nals(ffmpeg, size="2560x1440")
    fixture = _RTSPFixture(
        "normal",
        nals,
        canary,
        codec=codec,
        minor_media=(minor_codec, minor_nals),
        frame_interval=1.25 if minor_codec == "hevc" else 1.0,
        primary_frame_interval=1 / 25,
        # Analyzer sessions must survive the whole sequence of real HTTP switches.
        # Probe processes still close their own connections as soon as they finish.
        playback_duration=300.0,
        first_frame_delay=16.0 if minor_codec == "hevc" else 0.0,
    )
    onvif = _OnvifFixture(fixture.port)
    await onvif.start()
    state_dir = Path(tempfile.mkdtemp(prefix="keystone-rtsp-activation-"))
    original_discovery = aiport_module.discover_onvif_profiles
    camera_id = f"SYNTHETIC_{codec.upper()}_PROFILE"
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
    paired_url = f"{fixture.url}/main"
    config = Config(state_dir=state_dir)
    config.aiport.enabled = True
    config.aiport.substream_discovery = False
    config.ffmpeg_path = ffmpeg
    config.aiport.detect_fps = 1.0
    config.aiport.analyze_max_width = 640
    config.aiport.snapshot_max_width = 960
    lpr = None
    if models_dir is not None:
        required_models = (
            models_dir / "yolox" / "yolox_tiny.onnx",
            models_dir / "dfine-package" / "model_int8.onnx",
            models_dir / "lpr" / "plate_yolox_tiny_640.onnx",
            models_dir / "lpr" / "cct_xs_v2_global.onnx",
        )
        if any(not model.is_file() for model in required_models):
            raise AssertionError("model-backed activation smoke is missing a required model file")
        config.aiport.detector_variant = "yolox_tiny"
        config.aiport.detector_model_dir = str(models_dir / "yolox")
        config.aiport.detector_auto_download = False
        config.aiport.package_enabled = True
        config.aiport.package_model_dir = str(models_dir / "dfine-package")
        config.aiport.package_auto_download = False
        config.lpr.enabled = True
        config.lpr.native_protect = True
        config.lpr.model_dir = str(models_dir / "lpr")
        # The Preview's qualified model set includes the XS OCR weights. Keep this
        # model-backed path aligned with that set instead of the larger default S model.
        config.lpr.ocr_model = "cct_xs_v2"
        config.lpr.auto_download = False
    config.resolve_defaults()
    if models_dir is not None:
        lpr = LicensePlateRecognizer(config.lpr, acceleration=config.acceleration)
        await lpr.prepare()
    service = AiPortService(
        config,
        expected_fingerprint="0" * 64,
        detector=(
            None
            if models_dir is not None
            else type(
                "SyntheticDetector",
                (),
                {
                    "provider": "CPUExecutionProvider",
                    "status": lambda _self: {},
                    "detect": lambda _self, *_args, **_kwargs: asyncio.sleep(0, result=[]),
                },
            )()
        ),
        lpr=lpr,
    )
    camera = PairedCameraState(
        device_id=camera_id,
        stream_url=paired_url,
        width=2560,
        height=1440,
        fps=25,
        audio=False,
    )
    camera.enabled_types = (
        {"person", "vehicle", "package", "licensePlate"}
        if models_dir is not None
        else set()
    )
    if models_dir is not None:
        camera.package_detection_override = True
        camera.lpr_provider_override = "native"
        camera.package_state = PackageCameraState()
    camera.tracker = SmartDetectTracker(
        device_id=camera_id,
        snapshots=service.snapshots,
        allowed_types=set(),
        frame_aspect=2560 / 1440,
    )
    # Keep the real paired relay running throughout analysis switches.
    camera.relay = service._create_camera_relay(camera)
    camera.relay.start()
    service._cameras[camera_id] = camera

    async def discover(stream_url: str) -> list[OnvifProfileStream]:
        return await original_discovery(stream_url, ports=(onvif.port,))

    aiport_module.discover_onvif_profiles = discover
    dashboard_client: TestClient | None = None
    profile_request_timings: list[dict[str, object]] = []
    try:
        dashboard_client, csrf_headers, cookies = await _open_authenticated_dashboard(service)

        async def post_profile(profile_token: str | None, *, expected_status: int = 200):
            if profile_token is not None and expected_status == 200:
                option = next((item for item in camera.profile_catalog if item.profile.token == profile_token), None)
                reason = service._profile_eligibility_reason(camera, option) if option else "missing"
                if reason:
                    raise AssertionError(f"synthetic {profile_token} is not eligible: {reason}")
            started = time.monotonic()
            payload: dict[str, object] = {
                "deviceId": camera_id,
                "profileToken": profile_token,
                "detectFps": 1.0,
                "maxWidth": 640,
                "snapshotMaxWidth": 960,
            }
            if models_dir is not None:
                payload.update({"packageEnabled": True, "lprProvider": "native"})
            response = await dashboard_client.post(
                "/api/analysis/profile",
                json=payload,
                headers=csrf_headers,
                cookies=cookies,
            )
            if response.status != 202:
                raise AssertionError(
                    f"isolated Profile Update returned HTTP {response.status}; expected asynchronous HTTP 202"
                )
            accepted = await response.json()
            if not accepted.get("accepted") or not accepted.get("operationId"):
                raise AssertionError("Profile Update did not return a managed operation ID")
            operation_result = None
            operation_error = None
            deadline = asyncio.get_running_loop().time() + 180.0
            while asyncio.get_running_loop().time() < deadline:
                operation_response = await dashboard_client.get(
                    f"/api/analysis/profile/operations/{accepted['operationId']}",
                    headers={"X-Forwarded-Proto": "https", "Sec-Fetch-Site": "same-origin"},
                    cookies=cookies,
                )
                if operation_response.status != 200:
                    raise AssertionError(
                        f"analysis operation status returned HTTP {operation_response.status}"
                    )
                operation = await operation_response.json()
                if operation.get("status") == "succeeded":
                    operation_result = operation.get("result")
                    break
                if operation.get("status") == "failed":
                    operation_error = operation.get("error")
                    break
                await asyncio.sleep(0.1)
            terminal_status = 200 if operation_result is not None else 409 if operation_error else 202
            profile_request_timings.append(
                {
                    "selection": "follow_protect" if profile_token is None else "profile",
                    "httpStatus": terminal_status,
                    "requestStatus": response.status,
                    "elapsedMs": round((time.monotonic() - started) * 1000, 2),
                }
            )
            if terminal_status != expected_status:
                reason = operation_error if isinstance(operation_error, str) and re.fullmatch(
                    r"[a-z][a-z0-9_]{1,79}", operation_error
                ) else "unknown"
                raise AssertionError(
                    f"analysis operation completed with status {terminal_status} ({reason}); expected {expected_status}"
                )
            if operation_result is not None:
                return operation_result
            if operation_error is not None:
                if "rtsp://" in operation_error or "synthetic-password" in operation_error:
                    raise AssertionError("Profile Update error response exposed media credentials")
                return operation_error
            raise AssertionError("analysis profile operation did not finish within its bounded deadline")

        # Start with an actual Follow Protect Analyzer and let it produce frames before
        # exercising the profile transaction. This covers retiring a live Reader task,
        # rather than testing only a cold start into the candidate profile.
        service._ensure_analyzer(camera)
        paired_deadline = asyncio.get_running_loop().time() + 12.0
        while (
            len(camera.analysis_consumer_frame_times) < 2
            and asyncio.get_running_loop().time() < paired_deadline
        ):
            await asyncio.sleep(0.1)
        paired_process = camera.analysis_reader_process
        paired_frame_count = camera.analysis_reader_current_run_frames
        paired_consumer_count = len(camera.analysis_consumer_frame_times)
        if (
            paired_process is None
            or paired_process.returncode is not None
            or paired_frame_count < 2
            or paired_consumer_count < 2
        ):
            raise AssertionError(
                "Follow Protect Analyzer did not become active before profile switching"
            )
        if camera.package_state is not None:
            camera.package_state.followup_deadlines = [time.monotonic() - 1.0]
        old_analyzer_task = camera.analyzer_task
        old_reader_generation = camera.analysis_reader_generation

        fixture.media_available_at = time.monotonic() + (16.0 if minor_codec == "hevc" else 0.0)
        discovery_started = time.monotonic()
        original_paired_probe = aiport_module.probe_paired_relay
        if codec == "h264" and minor_codec == "h264":
            async def unavailable_paired_probe(*_args, **_kwargs):
                return None

            aiport_module.probe_paired_relay = unavailable_paired_probe
        try:
            if not await service.refresh_onvif_profiles(camera_id):
                raise AssertionError("synthetic ONVIF profile discovery did not complete")
        finally:
            aiport_module.probe_paired_relay = original_paired_probe
        if codec == "h264" and minor_codec == "h264":
            paired = next(item for item in camera.profile_catalog if item.matches_paired_stream)
            if (
                not paired.playback
                or paired.playback.get("transport") != "tcp"
                or paired.playback.get("status") != "playable"
                or not paired.playback.get("decodedFrames")
                or (paired.observed or {}).get("width") != 2560
            ):
                raise AssertionError("paired RTSP fallback did not verify the real source")
            print("RTSP_PAIRED_PROFILE_DIRECT_VERIFICATION_OK", flush=True)
        discovery_elapsed_ms = round((time.monotonic() - discovery_started) * 1000, 2)
        if minor_codec == "hevc" and discovery_elapsed_ms < 15_000:
            raise AssertionError("delayed HEVC profile unexpectedly passed before its media became available")
        if discovery_elapsed_ms > 60_000:
            raise AssertionError("HEVC profile verification exceeded its 60-second total budget")
        discovered = next(
            option for option in camera.profile_catalog
            if option.profile.token == minor_profile.token
        )
        observed = discovered.observed or {}
        if (
            discovered.playback is None
            or discovered.playback.get("status") != "playable"
            or observed.get("codec") != minor_codec
            or observed.get("width") != 640
            or observed.get("height") != 360
            or not isinstance(observed.get("fps"), float)
            or not 0.6 <= observed["fps"] <= 1.0
            or discovered.view_compatible is not True
        ):
            raise AssertionError(f"low-FPS {codec.upper()} profile did not pass media and view verification")

        result = await post_profile(minor_profile.token)
        deadline = asyncio.get_running_loop().time() + 16.0
        while (
            len(camera.analysis_consumer_frame_times) < 3
            and asyncio.get_running_loop().time() < deadline
        ):
            await asyncio.sleep(0.1)
        snapshot_frames = camera.snapshot_frames
        snapshot_count = snapshot_frames._count if snapshot_frames is not None else 0
        package_ready = service.package_detector.ready
        package_attempts = camera.package_inference_attempts
        lpr_ready = bool(service.native_lpr_provider and service.native_lpr_provider.ready)
        yolox_runs = camera.analysis_inference_runs
        if (
            result.get("active") is not True
            or old_analyzer_task is None
            or not old_analyzer_task.done()
            or camera.analysis_reader_generation <= old_reader_generation
            or camera.analysis_mode != "profile"
            or camera.analysis_generation != camera.analysis_reader_analysis_generation
            or camera.analysis_reader_input_mode != "direct_rtsp"
            or camera.analysis_reader_current_run_frames < 3
            or len(camera.analysis_consumer_frame_times) < 3
            or snapshot_count != 0  # 640px input reuses the analysis JPEG.
            or camera.analysis_output_resolution != (640, 360)
            or camera.analysis_reader_process is None
            or camera.analysis_reader_process.returncode is not None
            or camera.analysis_relay is not None
            or service._effective_snapshot_width(camera) != 960
            or (
                models_dir is not None
                and (
                    not package_ready
                    or package_attempts < 1
                    or camera.package_inference_failures != 0
                    or not lpr_ready
                    or yolox_runs < 1
                )
            )
        ):
            raise AssertionError(
                f"verified {codec.upper()} profile did not activate and complete multiple analyzer frames"
            )
        print(
            f"RTSP_{minor_codec.upper()}_PROFILE_ACTIVATION_OK "
            + json.dumps(
                {
                    "declaredCodec": minor_profile.encoding,
                    "pairedCodec": codec,
                    "observedCodec": observed.get("codec"),
                    "observedWidth": observed.get("width"),
                    "observedHeight": observed.get("height"),
                    "observedFps": observed.get("fps"),
                    "decodedFrames": discovered.playback.get("decodedFrames"),
                    "profileDiscoveryMs": discovery_elapsed_ms,
                    "pairedAnalyzerFrames": paired_frame_count,
                    "pairedConsumerCompletedFrames": paired_consumer_count,
                    "analysisMode": camera.analysis_mode,
                    "readerInputMode": camera.analysis_reader_input_mode,
                    "analysisGeneration": camera.analysis_generation,
                    "readerAnalysisGeneration": camera.analysis_reader_analysis_generation,
                    "readerFrames": camera.analysis_reader_current_run_frames,
                    "consumerCompletedFrames": len(camera.analysis_consumer_frame_times),
                    "snapshotOutputFrames": snapshot_count,
                    "snapshotReusesAnalysisFrame": snapshot_frames is None,
                    "analysisResolution": camera.analysis_output_resolution,
                    "snapshotMaxWidth": service._effective_snapshot_width(camera),
                    "firstFrameMs": camera.analysis_reader_first_frame_ms,
                    "httpApplyDurationMs": profile_request_timings[0]["elapsedMs"],
                    "packageReady": package_ready,
                    "packageInferenceAttempts": package_attempts,
                    "packageInferenceFailures": camera.package_inference_failures,
                    "nativeLprReady": lpr_ready,
                    "yoloxInferenceRuns": yolox_runs,
                }
            ),
            flush=True,
        )

        # Reject only new connections to the active substream. The live Analyzer
        # must continue while an independently requested probe fails.
        reader = camera.analysis_reader_process
        generation = camera.analysis_generation
        verified_observation = next(
            item.observed for item in camera.profile_catalog if item.profile.token == minor_profile.token
        )
        fixture.reject_new_profile_path = "/minor"
        camera.profile_last_attempt_mono = time.monotonic() - 31
        service._profile_global_last_attempt_mono = time.monotonic() - 3
        refresh_response = await dashboard_client.post(
            "/api/onvif/profiles/refresh",
            json={"deviceId": camera_id},
            headers=csrf_headers,
            cookies=cookies,
        )
        if refresh_response.status != 200 or not fixture.rejected_profile_requests:
            raise AssertionError("active-profile refresh did not exercise the rejected RTSP connection")
        refreshed = next(
            item for item in camera.profile_catalog if item.profile.token == minor_profile.token
        )
        if (
            not refreshed.playback
            or refreshed.playback.get("status") == "playable"
            or not refreshed.playback.get("cachedEvidenceStale")
            or refreshed.observed != verified_observation
        ):
            raise AssertionError("failed refresh did not preserve explicitly stale verified evidence")
        completed_after_refresh = camera.analysis_consumer_last_completed_mono
        completion_deadline = time.monotonic() + 10
        while (
            camera.analysis_consumer_last_completed_mono <= completed_after_refresh
            and time.monotonic() < completion_deadline
        ):
            await asyncio.sleep(0.1)
        runtime = service._analysis_stream_status(camera, time.monotonic())
        input_observation = runtime.get("activeReaderObserved") or {}
        if (
            camera.analysis_reader_process is not reader
            or camera.analysis_generation != generation
            or camera.analysis_consumer_last_completed_mono <= completed_after_refresh
            or input_observation.get("codec") != minor_codec
            or input_observation.get("width") != 640
            or input_observation.get("height") != 360
            or input_observation.get("profileMatched") is not True
        ):
            raise AssertionError("failed refresh interrupted or misreported the active Analyzer")
        rejected_before = fixture.rejected_profile_requests
        camera.profile_last_attempt_mono = time.monotonic() - 31
        service._profile_global_last_attempt_mono = time.monotonic() - 3
        if not await service.refresh_onvif_profiles(camera_id, verify_all=False, trigger="scheduled"):
            raise AssertionError("scheduled metadata refresh failed")
        if fixture.rejected_profile_requests != rejected_before:
            raise AssertionError("scheduled refresh reopened the unchanged active RTSP source")
        fixture.reject_new_profile_path = None
        camera.profile_last_attempt_mono = time.monotonic() - 31
        service._profile_global_last_attempt_mono = time.monotonic() - 3
        if not await service.refresh_onvif_profiles(camera_id, trigger="manual"):
            raise AssertionError("profile revalidation did not recover")
        recovered = next(item for item in camera.profile_catalog if item.profile.token == minor_profile.token)
        if not recovered.playback or recovered.playback.get("status") != "playable":
            raise AssertionError("profile verification did not recover after RTSP rejection")
        print(f"RTSP_{minor_codec.upper()}_ACTIVE_REFRESH_RECOVERY_OK", flush=True)

        follow_result = await post_profile(None)
        if follow_result.get("mode") != "follow_protect":
            raise AssertionError(f"Follow Protect could not be restored after the real {codec.upper()} switch")
        follow_deadline = asyncio.get_running_loop().time() + 12.0
        while (
            len(camera.analysis_consumer_frame_times) < 2
            and asyncio.get_running_loop().time() < follow_deadline
        ):
            await asyncio.sleep(0.1)
        if (
            camera.analysis_mode != "follow_protect"
            or len(camera.analysis_consumer_frame_times) < 2
            or camera.analysis_reader_process is None
            or camera.analysis_reader_process.returncode is not None
            or camera.analysis_generation != camera.analysis_reader_analysis_generation
        ):
            raise AssertionError("Follow Protect did not resume real Analyzer consumer work")

        # Repeat real HTTP transactions with the previous Analyzer running. The
        # paired Profile and Follow Protect share the same physical source.
        for token, expected_mode, expected_path in (
            (minor_profile.token, "profile", "/minor"),
            ("synthetic-main" if codec == "h264" else None,
             "profile" if codec == "h264" else "follow_protect", "/main"),
            (minor_profile.token, "profile", "/minor"),
            (None, "follow_protect", "/main"),
        ):
            previous_task = camera.analyzer_task
            completed_before = camera.analysis_consumer_last_completed_mono
            result = await post_profile(token)
            if (
                result.get("mode") != expected_mode
                or camera.analysis_mode != expected_mode
                or not service._analysis_stream_url(camera).endswith(expected_path)
                or camera.analysis_generation != camera.analysis_reader_analysis_generation
                or camera.analysis_consumer_last_completed_mono <= completed_before
                or camera.analysis_reader_process is None
                or camera.analysis_reader_process.returncode is not None
                or (previous_task is not camera.analyzer_task and previous_task and not previous_task.done())
            ):
                raise AssertionError("repeated profile switch did not complete on the requested reader")
        print(f"RTSP_{codec.upper()}_{minor_codec.upper()}_SWITCH_CYCLES_OK", flush=True)

        original_verify = aiport_module.verify_rtsp_profile_transport
        original_profile_refresh_settings = service._profile_refresh_settings
        short_activation_deadline_pending = False
        short_activation_deadline_applied = False

        def profile_settings_with_short_activation_deadline() -> dict[str, object]:
            nonlocal short_activation_deadline_pending, short_activation_deadline_applied
            settings = original_profile_refresh_settings()
            if short_activation_deadline_pending:
                settings["analysisActivationTimeoutSeconds"] = 5
                short_activation_deadline_pending = False
                short_activation_deadline_applied = True
            return settings

        async def validate_then_silence_candidate(*args, **kwargs):
            nonlocal short_activation_deadline_pending
            playback = await original_verify(*args, **kwargs)
            if str(args[2] if len(args) > 2 else kwargs.get("url", "")).endswith("/minor"):
                # Fail only the actual Analyzer's fresh session, after hardened RTSP
                # validation succeeds. Shorten only the transaction's activation deadline;
                # rollback must retain the normal Reader startup budget.
                fixture.silent_profile_path = "/minor"
                service._profile_refresh_settings = profile_settings_with_short_activation_deadline
                short_activation_deadline_pending = True
            return playback

        aiport_module.verify_rtsp_profile_transport = validate_then_silence_candidate
        try:
            failure_response = await post_profile(
                minor_profile.token,
                expected_status=409,
            )
            if failure_response != "analysis_reader_first_frame_timeout":
                raise AssertionError("silent candidate did not return a classified controlled rollback")
            if not short_activation_deadline_applied:
                raise AssertionError("timeout fixture did not shorten only the activation transaction deadline")
        finally:
            aiport_module.verify_rtsp_profile_transport = original_verify
            service._profile_refresh_settings = original_profile_refresh_settings

        rollback_deadline = asyncio.get_running_loop().time() + 12.0
        while (
            len(camera.analysis_consumer_frame_times) < 2
            and asyncio.get_running_loop().time() < rollback_deadline
        ):
            await asyncio.sleep(0.1)
        if (
            camera.analysis_mode != "follow_protect"
            or camera.analysis_switch_failure != "analysis_reader_first_frame_timeout"
            or len(camera.analysis_consumer_frame_times) < 2
            or camera.analysis_reader_process is None
            or camera.analysis_reader_process.returncode is not None
            or camera.analysis_generation != camera.analysis_reader_analysis_generation
        ):
            raise AssertionError("real candidate timeout did not restore an active Follow Protect Analyzer")
        print(
            f"RTSP_{codec.upper()}_PROFILE_ROLLBACK_OK "
            + json.dumps(
                {
                    "failureReason": camera.analysis_switch_failure,
                    "analysisMode": camera.analysis_mode,
                    "analysisGeneration": camera.analysis_generation,
                    "readerAnalysisGeneration": camera.analysis_reader_analysis_generation,
                    "readerInputMode": camera.analysis_reader_input_mode,
                    "consumerCompletedFrames": len(camera.analysis_consumer_frame_times),
                    "readerRunning": camera.analysis_reader_process.returncode is None,
                    "failedApplyHttpStatus": profile_request_timings[-1]["httpStatus"],
                    "failedApplyDurationMs": profile_request_timings[-1]["elapsedMs"],
                }
            ),
            flush=True,
        )
    finally:
        if dashboard_client is not None:
            await dashboard_client.close()
        await service._stop_camera_pipelines(camera)
        aiport_module.discover_onvif_profiles = original_discovery
        fixture.close()
        await onvif.close()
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


async def check_profile_restart(state_dir: Path) -> None:
    """Run twice in the same disposable AIO container with a persistent state mount."""
    ffmpeg = "/usr/bin/ffmpeg"
    verify_profile_media_tools(ffmpeg, ffprobe_path="/usr/bin/ffprobe")
    canary = _Canary()
    fixture = _RTSPFixture("normal", _frame_nals(ffmpeg, size="640x360"), canary,
                           frame_interval=1.0, primary_frame_interval=1 / 25, playback_duration=300.0)
    onvif = _OnvifFixture(fixture.port)
    await onvif.start()
    original_discovery = aiport_module.discover_onvif_profiles

    async def discover(stream_url: str) -> list[OnvifProfileStream]:
        return await original_discovery(stream_url, ports=(onvif.port,))

    aiport_module.discover_onvif_profiles = discover
    config = Config(state_dir=state_dir)
    config.aiport.enabled = True
    config.ffmpeg_path = ffmpeg
    config.resolve_defaults()
    service = AiPortService(
        config, expected_fingerprint="0" * 64,
        detector=type("SyntheticDetector", (), {
            "provider": "CPUExecutionProvider",
            "status": lambda _self: {},
            "detect": lambda _self, *_args, **_kwargs: asyncio.sleep(0, result=[]),
        })(),
    )
    # DeviceStateStore accepts the same 12-digit hexadecimal identity as paired cameras.
    device_id = "020000000001"
    restoring = bool(service._analysis_profiles.get(device_id, {}).get("profileToken"))
    try:
        reply = await service._handle_onvif_stream_control(
            {"deviceID": device_id, "streamUrl": f"{fixture.url}/main",
             "width": 2560, "height": 1440, "fps": 25, "audio": False},
            onvif=True,
        )
        if reply.get("status") != "started":
            raise AssertionError("isolated pairing startup failed")
        cam = service._cameras[device_id]
        if not restoring:
            if not await service.refresh_onvif_profiles(device_id):
                raise AssertionError("isolated discovery failed before persistence")
            await service.update_analysis_profile({"deviceId": device_id, "profileToken": "synthetic-minor"})
        deadline = asyncio.get_running_loop().time() + 150
        while (cam.analysis_mode != "profile" or len(cam.analysis_consumer_frame_times) < 3
               or cam.analysis_generation != cam.analysis_reader_analysis_generation):
            if asyncio.get_running_loop().time() >= deadline:
                raise AssertionError("persisted profile did not resume real analysis")
            await asyncio.sleep(0.1)
        if (cam.analysis_profile_token != "synthetic-minor"
                or cam.analysis_reader_input_mode != "direct_rtsp"
                or not service._analysis_stream_url(cam).endswith("/minor")
                or cam.analysis_reader_process is None or cam.analysis_reader_process.returncode is not None):
            raise AssertionError("restored profile is not the active RTSP input")
        print("RTSP_PROFILE_RESTART_RESTORED_OK" if restoring else "RTSP_PROFILE_RESTART_SAVED_OK", flush=True)
    finally:
        if device_id in service._cameras:
            await service._stop_camera_pipelines(service._cameras[device_id])
        aiport_module.discover_onvif_profiles = original_discovery
        fixture.close()
        await onvif.close()
        canary.close()


async def _assert_skewed_timestamp_profile(ffmpeg: str, ffprobe: str) -> None:
    """A slow RTP clock must not prevent bounded, real decoded-frame verification."""
    canary = _Canary()
    fixture = _RTSPFixture(
        "normal", _frame_nals(ffmpeg, size="640x360"), canary,
        frame_interval=1.0, playback_duration=40.0, timestamp_step=9000,
    )
    try:
        report = await verify_rtsp_profile_transport(
            ffprobe, ffmpeg, fixture.url, transport="tcp", timeout=12.0,
        )
        if (report.get("status") != "playable" or not report.get("decodedFrames")
                or not report.get("keyFrameObserved") or not report.get("mediaPackets")):
            raise AssertionError("skewed RTP clock prevented real profile verification")
        print("RTSP_SKEWED_TIMESTAMPS_OK", flush=True)
    finally:
        fixture.close()
        canary.close()


async def main(models_dir: Path | None = None) -> None:
    manifest = verify_profile_media_tools("/usr/bin/ffmpeg", ffprobe_path="/usr/bin/ffprobe")
    if manifest.get("rtsp_redirect_policy") != "reject":
        raise AssertionError("AIO FFmpeg manifest does not require redirect rejection")
    global _FRAME_NALS
    _FRAME_NALS = _frame_nals("/usr/bin/ffmpeg")
    await _assert_same_source_playable("/usr/bin/ffmpeg", "/usr/bin/ffprobe")
    await _assert_skewed_timestamp_profile("/usr/bin/ffmpeg", "/usr/bin/ffprobe")
    await _assert_profile_activation(
        "/usr/bin/ffmpeg", "/usr/bin/ffprobe", codec="h264", models_dir=models_dir,
    )
    await _assert_profile_activation(
        "/usr/bin/ffmpeg", "/usr/bin/ffprobe", codec="hevc", models_dir=models_dir,
    )
    await _assert_profile_activation(
        "/usr/bin/ffmpeg", "/usr/bin/ffprobe", codec="h264", minor_codec="hevc", models_dir=models_dir,
    )
    await _assert_profile_activation(
        "/usr/bin/ffmpeg", "/usr/bin/ffprobe", codec="hevc", minor_codec="h264", models_dir=models_dir,
    )
    await _assert_redirect_blocked("/usr/bin/ffmpeg", "/usr/bin/ffprobe")
    await _assert_redirect_blocked("/usr/bin/ffmpeg", "/usr/bin/ffprobe", loop=True)
    await _assert_sdp_target_blocked("/usr/bin/ffmpeg", "/usr/bin/ffprobe")
    print("RTSP_SAFETY_REGRESSION_OK", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--models-dir",
        type=Path,
        help="Optional read-only model tree containing yolox/, dfine-package/, and lpr/.",
    )
    parser.add_argument("--restart-check-dir", type=Path,
                        help="Persist a synthetic profile across two container starts in this directory.")
    args = parser.parse_args()
    if args.restart_check_dir:
        asyncio.run(check_profile_restart(args.restart_check_dir))
    else:
        asyncio.run(main(models_dir=args.models_dir))
