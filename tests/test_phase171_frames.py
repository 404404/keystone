"""Phase 17.1 frames regressions."""

from unittest.mock import AsyncMock

from test_aiport import _analyzer_camera, _make_jpeg

from keystone import aiport


async def test_snapshot_rejects_cached_frame_after_relay_restart(tmp_path, monkeypatch):
    svc, cam = _analyzer_camera(tmp_path)
    cam.analysis_stream = "substream"
    cam.relay = svc._create_camera_relay(cam)
    cam.analysis_relay = svc._create_substream_relay(cam, "rtsp://192.0.2.1/sub", analysis_only=True)
    cam.analysis_dimensions = (640, 360)
    cam.relay._stream_established = cam.analysis_relay._stream_established = True
    cam.analysis_relay.video_dimensions = (640, 360)
    monkeypatch.setattr(cam.relay, "fresh_video_clocks", lambda: (100_000, 42_000))
    cam.latest_frame_identity = aiport._AnalysisFrameIdentity.capture(cam, cam.analysis_dimensions)
    cam.latest_frame = _make_jpeg()
    import time
    cam.latest_frame_at = time.monotonic()
    upload = AsyncMock()
    monkeypatch.setattr(svc, "_upload_snapshot", upload)
    try:
        assert svc._live_analyzer_frames(cam)[1] == cam.latest_frame
        cam.relay.restarts += 1
        result = await svc._handle_get_request({"what": "snapshot", "uri": "http://example.invalid/s", "deviceID": cam.device_id})
        assert result["statusCode"] == 404
        upload.assert_not_awaited()
    finally:
        await svc._stop_camera_pipelines(cam)
