"""Regression tests for recording, preview and analysis lifecycle isolation."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from test_aiport import _analyzer_camera

from keystone import aiport, aiport_flv


async def test_recording_survives_reader_cancellation_and_last_sink_close(tmp_path, monkeypatch):
    svc, cam = _analyzer_camera(tmp_path)
    cam.audio = False
    monkeypatch.setattr(aiport_flv.FlvStreamRelay, "start", Mock())
    monkeypatch.setattr(svc, "_ensure_analyzer", Mock())
    cam.relay = relay = svc._create_camera_relay(cam)
    relay.set_channel("video1", "tcp://192.0.2.1:7550", "recording")
    cam.channels["video1"] = ("tcp://192.0.2.1:7550", "recording")
    cancelling, release = asyncio.Event(), asyncio.Event()

    async def retiring_reader():
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelling.set()
            await release.wait()
            raise

    cam.analyzer_task = asyncio.create_task(retiring_reader())
    await asyncio.sleep(0)
    replacement = asyncio.create_task(svc._restart_analyzer_after_profile_change(cam))
    try:
        await asyncio.wait_for(cancelling.wait(), 2)
        await svc._handle_change_video_settings(
            {
                "deviceID": cam.device_id,
                "video": {"video1": {"avSerializer": {"destinations": ["file:///dev/null"]}}},
            }
        )
        assert cam.relay is relay and not relay._stopped and relay.has_local_consumers
    finally:
        release.set()
        await replacement
        await svc._stop_camera_pipelines(cam)


async def test_preview_channels_share_and_do_not_stop_recording(tmp_path, monkeypatch):
    svc, cam = _analyzer_camera(tmp_path)
    cam.audio = True
    monkeypatch.setattr(aiport_flv.FlvStreamRelay, "start", Mock())
    cam.relay = main = svc._create_camera_relay(cam)
    main.set_channel("video1", "tcp://192.0.2.1:7550", "recording")
    cam.channels["video1"] = ("tcp://192.0.2.1:7550", "recording")
    selected = SimpleNamespace(
        url="rtsp://192.0.2.2/sub", profile_token="sub", width=640, height=360, fps=5
    )
    monkeypatch.setattr(aiport, "discover_onvif_substream", AsyncMock(return_value=selected))
    monkeypatch.setattr(aiport_flv.FlvStreamRelay, "wait_until_ready", AsyncMock(return_value=True))
    try:
        assert await svc._discover_and_attach_substream(cam, cam.stream_url)
        assert cam.substream_relay is None
        sink = {"avSerializer": {"destinations": ["tcp://192.0.2.1:7551"]}}
        await svc._handle_change_video_settings(
            {"deviceID": cam.device_id, "video": {"video2": sink, "video3": sink}}
        )
        preview = cam.substream_relay
        assert (
            preview is not None
            and preview.include_audio
            and set(preview.active_channels) == {"video2", "video3"}
        )
        assert cam.relay is main and main.active_channels == ["video1"]
        await svc._handle_change_video_settings(
            {
                "deviceID": cam.device_id,
                "video": {
                    "video2": {"avSerializer": {"destinations": ["file:///dev/null"]}},
                    "video3": {"avSerializer": {"destinations": ["file:///dev/null"]}},
                },
            }
        )
        assert cam.substream_relay is None and preview._stopped
        assert cam.relay is main and not main._stopped and main.active_channels == ["video1"]
    finally:
        await svc._stop_camera_pipelines(cam)


@pytest.mark.parametrize("audio", [False, True])
async def test_late_preview_uses_current_audio_setting(tmp_path, monkeypatch, audio):
    svc, cam = _analyzer_camera(tmp_path)
    cam.audio = audio
    monkeypatch.setattr(aiport_flv.FlvStreamRelay, "start", Mock())
    cam.relay = svc._create_camera_relay(cam)
    cam.substream_url = "rtsp://192.0.2.2/sub"
    cam.substream_ready = True
    try:
        sink = {"avSerializer": {"destinations": ["tcp://192.0.2.1:7551"]}}
        await svc._handle_change_video_settings(
            {"deviceID": cam.device_id, "video": {"video2": sink}}
        )
        assert cam.substream_relay is not None
        assert cam.substream_relay.include_audio is audio
        assert cam.substream_relay._should_transcode_audio() is audio
    finally:
        await svc._stop_camera_pipelines(cam)


def test_fixed_profile_keeps_hardened_rtsp_when_preview_uses_same_target(tmp_path):
    svc, cam = _analyzer_camera(tmp_path)
    paired = SimpleNamespace(
        profile=SimpleNamespace(token="main", source_token="src", source_config_token="cfg"),
        matches_paired_stream=True,
        view_compatible=True,
        rtsp_url=cam.stream_url,
    )
    sub = SimpleNamespace(
        profile=SimpleNamespace(token="sub", source_token="src", source_config_token="cfg"),
        matches_paired_stream=False,
        view_compatible=True,
        rtsp_url="rtsp://192.0.2.2/sub",
    )
    cam.profile_catalog = [paired, sub]
    cam.analysis_mode = "profile"
    cam.analysis_profile_token = "sub"
    cam.analysis_source_token = "src"
    cam.analysis_source_config_token = "cfg"
    cam.substream_url = sub.rtsp_url
    cam.substream_ready = True
    cam.relay = svc._create_camera_relay(cam)
    route = svc._resolve_media_route(cam)
    assert route.recording_url == cam.stream_url
    assert route.preview_url == route.analysis_url == sub.rtsp_url
    assert not route.reuse_paired_reader
    assert svc._local_analysis_flv_relay(cam) is None


def test_unverified_fixed_profile_never_falls_back_to_recording(tmp_path):
    svc, cam = _analyzer_camera(tmp_path)
    cam.analysis_mode = "profile"
    cam.analysis_profile_token = "missing"
    route = svc._resolve_media_route(cam)
    assert route.analysis_url == "" and route.wait_reason == "fixed_profile_not_found"
    assert svc._local_analysis_flv_relay(cam) is None
