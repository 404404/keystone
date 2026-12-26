"""Phase 17.1 preview regressions."""

import pytest
from test_aiport import _analyzer_camera


@pytest.mark.parametrize("probing", [False, True])
@pytest.mark.parametrize("audio", [False, True])
async def test_late_preview_reuses_analysis_relay(tmp_path, probing, audio):
    svc, cam = _analyzer_camera(tmp_path)
    cam.audio = audio
    cam.substream_url = "rtsp://192.0.2.1/sub"
    cam.substream_ready = True
    relay = svc._create_substream_relay(cam, cam.substream_url, analysis_only=True)
    relay._stream_established = True
    if probing:
        cam.analysis_probe_relay = relay
    else:
        cam.analysis_relay = relay
    try:
        assert await svc._ensure_substream_relay(cam) is relay
        assert relay.include_audio is audio
    finally:
        await svc._stop_camera_pipelines(cam)
        if not relay.stopped:
            await relay.stop()


async def test_failed_replacement_probe_keeps_preview_on_recording(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    from keystone import aiport, aiport_flv

    svc, cam = _analyzer_camera(tmp_path)
    cam.relay = svc._create_camera_relay(cam)
    old = svc._create_substream_relay(cam, "rtsp://192.0.2.1/old", analysis_only=True)
    old._stream_established = True
    cam.analysis_relay = cam.substream_relay = old
    cam.substream_url = old.rtsp_url
    for channel in ("video2", "video3"):
        target = ("tcp://192.0.2.2:7550", "synthetic")
        cam.channels[channel] = target
        old.set_channel(channel, *target)
    selected = SimpleNamespace(url="rtsp://192.0.2.1/new", profile_token="new",
                               width=640, height=360, fps=5)
    monkeypatch.setattr(aiport, "discover_onvif_substream", AsyncMock(return_value=selected))
    monkeypatch.setattr(aiport_flv.FlvStreamRelay, "start", Mock())
    monkeypatch.setattr(aiport_flv.FlvStreamRelay, "wait_until_ready", AsyncMock(return_value=False))
    try:
        assert not await svc._discover_and_attach_substream(cam, cam.stream_url)
        assert set(cam.relay.active_channels) == {"video2", "video3"}
        assert cam.analysis_relay is old and not old.stopped
        assert not old.active_channels
    finally:
        await svc._stop_camera_pipelines(cam)
        await old.stop()
