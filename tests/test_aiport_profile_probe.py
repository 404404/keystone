"""Unit tests for bounded FFprobe metadata parsing and candidate sampling."""

from __future__ import annotations

import asyncio
import json

from keystone.aiport_profile_probe import parse_ffprobe_video, probe_rtsp_profile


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
        "fps": 25.0,
        "bitrateKbps": 300.0,
        "sampleSeconds": 0.08,
    }


def test_parse_ffprobe_video_rejects_invalid_or_missing_video_stream():
    assert parse_ffprobe_video(b"not-json") is None
    assert parse_ffprobe_video(b'{"streams": []}') is None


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

        async def wait(self):
            self.returncode = 0
            return 0

        def kill(self):
            self.returncode = -9

    async def create_subprocess_exec(*_args, **_kwargs):
        return FakeProcess()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", create_subprocess_exec)
    observed = await probe_rtsp_profile(
        "/usr/bin/ffprobe",
        "rtsp://user:secret@192.0.2.10/profile2",
    )

    assert observed == {
        "codec": "h265",
        "width": 640,
        "height": 360,
        "fps": 10.0,
        "bitrateKbps": 80.0,
        "sampleSeconds": 0.1,
    }
