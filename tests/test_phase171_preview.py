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
