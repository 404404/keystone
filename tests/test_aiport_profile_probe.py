"""Unit tests for bounded FFprobe metadata parsing and candidate sampling."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime

from keystone.aiport_profile_probe import (
    parse_ffprobe_video,
    probe_rtsp_profile,
    verify_rtsp_profile_transport,
)


def test_parse_ffprobe_video_measures_packets_separately_from_stream_declarations():
    raw = json.dumps(
        {
            "streams": [{"codec_name": "h264", "width": 1280, "height": 720}],
            "packets": [
                {"pts_time": "0.000", "size": "1000"},
                {"pts_time": "0.040", "size": "1200"},
                {"pts_time": "0.080", "size": "800"},
            ],
        }
    ).encode()
    observed = parse_ffprobe_video(raw)

    assert observed == {
        "codec": "h264",
        "width": 1280,
        "height": 720,
        "sampleAspectRatio": None,
        "displayAspectRatio": None,
        "fps": 25.0,
        "bitrateKbps": 300.0,
        "sampleSeconds": 0.08,
        "decodedFrames": None,
    }


def test_parse_ffprobe_video_rejects_invalid_or_missing_video_stream():
    assert parse_ffprobe_video(b"not-json") is None
    assert parse_ffprobe_video(b'{"streams": []}') is None


def test_parse_ffprobe_video_keeps_sample_and_display_aspect_ratios():
    raw = json.dumps({
        "streams": [{
            "codec_name": "h264",
            "width": 704,
            "height": 576,
            "sample_aspect_ratio": "32:22",
            "display_aspect_ratio": "16:9",
        }],
        "packets": [],
    }).encode()
    observed = parse_ffprobe_video(raw)
    assert observed is not None
    assert observed["sampleAspectRatio"] == "32:22"
    assert observed["displayAspectRatio"] == "16:9"


def test_parse_ffprobe_video_keeps_dimensions_when_frame_count_is_unavailable():
    raw = json.dumps(
        {"streams": [{"codec_name": "h264", "width": 640, "height": 360, "nb_read_frames": "N/A"}]}
    ).encode()

    assert parse_ffprobe_video(raw) == {
        "codec": "h264",
        "width": 640,
        "height": 360,
        "sampleAspectRatio": None,
        "displayAspectRatio": None,
        "fps": None,
        "bitrateKbps": None,
        "sampleSeconds": None,
        "decodedFrames": None,
    }


async def test_probe_rtsp_profile_returns_bounded_video_measurements(monkeypatch):
    raw = json.dumps(
        {
            "streams": [{"codec_name": "h265", "width": 640, "height": 360}],
            "packets": [
                {"pts_time": "1.0", "size": "500"},
                {"pts_time": "1.1", "size": "500"},
            ],
        }
    ).encode()
    stdout = asyncio.StreamReader()
    stdout.feed_data(raw)
    stdout.feed_eof()

    class FakeProcess:
        returncode = None

        def __init__(self):
            self.stdout = stdout
            self.stderr = asyncio.StreamReader()
            self.stderr.feed_eof()

        async def wait(self):
            self.returncode = 0
            return 0

        def kill(self):
            self.returncode = -9

    async def create_subprocess_exec(*_args, **_kwargs):
        return FakeProcess()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", create_subprocess_exec)
    monkeypatch.setattr(
        "keystone.aiport_profile_probe.verify_profile_media_tools", lambda *_args, **_kwargs: {}
    )
    observed = await probe_rtsp_profile(
        "/usr/bin/ffprobe",
        "rtsp://user:secret@192.0.2.10/profile2",
    )

    assert observed is not None
    observed_at = datetime.fromisoformat(observed.pop("observedAt"))
    assert observed_at.tzinfo is not None
    assert observed == {
        "codec": "h265",
        "width": 640,
        "height": 360,
        "sampleAspectRatio": None,
        "displayAspectRatio": None,
        "fps": 10.0,
        "bitrateKbps": 80.0,
        "sampleSeconds": 0.1,
        "decodedFrames": None,
    }


async def test_transport_verification_reports_negotiation_packets_keyframe_and_decode(monkeypatch):
    probe_json = json.dumps(
        {
            "streams": [{"codec_name": "h264", "width": 1280, "height": 720}],
            "packets": [
                {"pts_time": "0.0", "size": "100", "flags": "K_"},
                {"pts_time": "0.1", "size": "120", "flags": "__"},
            ],
        }
    ).encode()
    seen: list[tuple[str, float]] = []
    probe_args: list[str] = []
    decode_args: list[str] = []

    async def run(executable, args, *, timeout, env=None):
        transport = args[args.index("-rtsp_transport") + 1]
        seen.append((transport, timeout))
        if executable.endswith("ffprobe"):
            probe_args.extend(args)
            return 0, probe_json, False, "completed"
        decode_args.extend(args)
        return 0, b"frame=1\nprogress=end\n", False, "completed"

    monkeypatch.setattr("keystone.aiport_profile_probe._run_probe_command", run)
    monkeypatch.setattr(
        "keystone.aiport_profile_probe.verify_profile_media_tools", lambda *_args, **_kwargs: {}
    )
    report = await verify_rtsp_profile_transport(
        "/usr/bin/ffprobe",
        "/usr/bin/ffmpeg",
        "rtsp://fixture-user:fixture-password@192.0.2.10/sub",
        transport="tcp",
        timeout=10,
    )

    encoded = json.dumps(report)
    assert "fixture-user" not in encoded and "fixture-password" not in encoded
    assert "rtsp://" not in encoded
    assert report["status"] == "playable"
    assert report["rtspNegotiated"] is True
    assert report["mediaPackets"] == 2
    assert report["keyFrameObserved"] is True
    assert report["decodedFrames"] == 1
    assert report["observed"]["observedAt"].endswith("+00:00")
    assert "-show_packets" in probe_args
    assert "-show_frames" not in probe_args
    assert any("packet=pts_time,size,flags" in arg for arg in probe_args)
    probe_timeout = seen[0][1]
    probe_interval = int(
        probe_args[probe_args.index("-read_intervals") + 1].removeprefix("%+")
    )
    assert 0 < probe_interval < probe_timeout
    decode_timeout_us = int(decode_args[decode_args.index("-timeout") + 1])
    assert 0 < decode_timeout_us <= 20_000_000
    assert "-rw_timeout" not in decode_args
    assert seen[0][0] == seen[1][0] == "tcp"
    assert all(0 < timeout <= 20 for _, timeout in seen)


async def test_transport_verification_allows_a_bounded_longer_gop_probe_window(monkeypatch):
    probe_json = json.dumps(
        {
            "streams": [{"codec_name": "hevc", "width": 640, "height": 360}],
            "packets": [
                {"pts_time": "0.0", "size": "100", "flags": "K_"},
                {"pts_time": "1.25", "size": "120", "flags": "__"},
            ],
        }
    ).encode()
    probe_args: list[str] = []

    async def run(executable, args, *, timeout, env=None):
        if executable.endswith("ffprobe"):
            probe_args.extend(args)
            return 0, probe_json, False, "completed"
        return 0, b"frame=1\nprogress=end\n", False, "completed"

    monkeypatch.setattr("keystone.aiport_profile_probe._run_probe_command", run)
    monkeypatch.setattr(
        "keystone.aiport_profile_probe.verify_profile_media_tools", lambda *_args, **_kwargs: {}
    )
    result = await verify_rtsp_profile_transport(
        "/usr/bin/ffprobe", "/usr/bin/ffmpeg",
        "rtsp://fixture-user:fixture-password@192.0.2.10/sub",
        transport="tcp", timeout=20.0,
    )

    assert result["status"] == "playable"
    assert result["observed"]["codec"] == "hevc"
    assert result["observed"]["fps"] == 0.8
    assert int(probe_args[probe_args.index("-read_intervals") + 1].removeprefix("%+")) == 12


async def test_transport_verification_requires_packet_keyframe_flag(monkeypatch):
    probe_json = json.dumps(
        {
            "streams": [{"codec_name": "h264", "width": 1280, "height": 720}],
            "packets": [{"pts_time": "0.0", "size": "100", "flags": "__"}],
        }
    ).encode()

    async def run(executable, _args, *, timeout, env=None):
        assert executable.endswith("ffprobe")
        return 0, probe_json, False, "completed"

    monkeypatch.setattr("keystone.aiport_profile_probe._run_probe_command", run)
    monkeypatch.setattr(
        "keystone.aiport_profile_probe.verify_profile_media_tools", lambda *_args, **_kwargs: {}
    )
    report = await verify_rtsp_profile_transport(
        "/usr/bin/ffprobe",
        "/usr/bin/ffmpeg",
        "rtsp://fixture-user:fixture-password@192.0.2.10/sub",
        transport="tcp",
        timeout=20,
    )

    assert report["mediaPackets"] == 1
    assert report["keyFrameObserved"] is False
    assert report["reason"] == "no_keyframe_observed"
    assert report["decodedFrames"] == 0


async def test_transport_verification_rejects_redirect_and_overlong_budget(monkeypatch):
    async def redirected(*_args, **_kwargs):
        return 1, b"", True, "redirect_rejected"

    monkeypatch.setattr("keystone.aiport_profile_probe._run_probe_command", redirected)
    monkeypatch.setattr(
        "keystone.aiport_profile_probe.verify_profile_media_tools", lambda *_args, **_kwargs: {}
    )
    report = await verify_rtsp_profile_transport(
        "/usr/bin/ffprobe", "/usr/bin/ffmpeg", "rtsp://fixture@192.0.2.10/sub",
        transport="tcp", timeout=20,
    )
    assert report["status"] == "incompatible"
    assert report["redirectRejected"] is True

    try:
        await verify_rtsp_profile_transport(
            "/usr/bin/ffprobe", "/usr/bin/ffmpeg", "rtsp://fixture@192.0.2.10/sub",
            transport="tcp", timeout=20.1,
        )
    except ValueError as exc:
        assert "20 seconds" in str(exc)
    else:
        raise AssertionError("probe accepted a duration above the 20-second cap")


async def test_independent_profile_probe_rejects_dns_before_subprocess(monkeypatch):
    async def unexpected_subprocess(*_args, **_kwargs):
        raise AssertionError("DNS hostname reached FFprobe")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", unexpected_subprocess)
    try:
        await probe_rtsp_profile("/usr/bin/ffprobe", "rtsp://camera.example/stream")
    except ValueError as exc:
        assert "source_not_allowed" in str(exc)
    else:
        raise AssertionError("independent profile accepted a DNS hostname")


async def test_independent_profile_verification_rejects_udp():
    try:
        await verify_rtsp_profile_transport(
            "/usr/bin/ffprobe",
            "/usr/bin/ffmpeg",
            "rtsp://192.0.2.10/sub",
            transport="udp",
        )
    except ValueError as exc:
        assert "TCP" in str(exc)
    else:
        raise AssertionError("independent profile verification accepted UDP")
