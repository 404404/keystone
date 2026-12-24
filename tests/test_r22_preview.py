import asyncio
from collections import deque
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from aiohttp.test_utils import TestClient, TestServer

from keystone.aiport import AiPortService, PairedCameraState
from keystone.config import Config
from keystone.hd_snapshot import HdSnapshots
from keystone.live_preview import LivePreviews, Preview, boxes_at
from keystone.web_ui import create_status_app


@pytest.mark.asyncio
async def test_advanced_camera_features_persist_without_reader_restart(tmp_path):
    cfg = Config(state_dir=tmp_path / "state")
    cfg.aiport.enabled = True
    cfg.aiport.plate_osd["020000000001"] = {"regions": [[0.1, 0.1, 0.5, 0.2]]}
    cfg.resolve_defaults()
    service = AiPortService(cfg, expected_fingerprint="0" * 64)
    cam = PairedCameraState(device_id="020000000001", stream_url="rtsp://127.0.0.1/main")
    service._cameras[cam.device_id] = cam
    generation = cam.analysis_generation
    result = await service.update_analysis_profile({
        "deviceId": cam.device_id, "hdSnapshotsEnabled": True,
        "protectOverlayEnabled": True, "plateOsdEnabled": True, "inferenceMode": "fixed",
    })
    assert not result["readerRestarted"] and cam.analysis_generation == generation
    restored = AiPortService(cfg, expected_fingerprint="0" * 64)
    assert restored._analysis_profiles[cam.device_id]["inferenceMode"] == "fixed"
    for key in ("hdSnapshotsEnabled", "protectOverlayEnabled", "plateOsdEnabled"):
        assert restored._camera_feature_enabled(cam.device_id, key)
    with pytest.raises(ValueError, match="OSD regions"):
        service._cameras["020000000002"] = PairedCameraState(
            device_id="020000000002", stream_url="rtsp://127.0.0.1/other"
        )
        await service.update_analysis_profile({"deviceId": "020000000002", "plateOsdEnabled": True})


def test_interpolation_is_bounded_by_generation_and_age():
    samples = deque([
        (1000, 2, {1: ("person", (0., 0., .4, .4))}),
        (2000, 2, {1: ("person", (.2, .2, .6, .6))}),
    ])
    assert boxes_at(samples, 1500, 2) == [("person", (.1, .1, .5, .5))]
    assert boxes_at(samples, 1500, 3) == []
    assert boxes_at(samples, 4000, 2) == []
    assert boxes_at(samples, 500, 2) == []


@pytest.mark.parametrize("field", ["live_preview_fps", "protect_overlay_fps"])
@pytest.mark.parametrize("value", [0, 6, 11, True, 5.0])
def test_preview_rates_reject_invalid_values(tmp_path, field, value):
    cfg = Config(state_dir=tmp_path)
    setattr(cfg.aiport, field, value)
    with pytest.raises(ValueError, match=field):
        cfg.resolve_defaults()


def test_preview_status_is_bounded_and_handles_equal_timestamps(monkeypatch):
    monkeypatch.setattr("keystone.live_preview.time.monotonic", lambda: 10.0)
    previews = LivePreviews()
    state = previews.cameras["CAM"] = Preview()
    state.frame_times.extend([9.0, 9.0])
    assert previews.status("CAM", available=True)["actualFps"] is None
    state.frame_times.append(9.2)
    assert previews.status("CAM", available=True)["actualFps"] == 10
    for i in range(140):
        previews._remember(str(i), "decoder_failed")
    assert len(previews.errors) == 128
    assert previews.status("139", available=False)["lastError"] == "decoder_failed"


@pytest.mark.asyncio
async def test_snapshot_upload_waits_only_for_matching_camera_without_cancelling_work(monkeypatch):
    snapshots = HdSnapshots("ffmpeg")
    release = asyncio.Event()

    async def run(*_args):
        await release.wait()

    monkeypatch.setattr(snapshots, "_run", run)
    snapshots.request("CAM", None, {"smartDetectSnapshotFullFoV": "full.jpg",
                                    "smartDetectSnapshots": [{"smartDetectSnapshot": "crop.jpg"}]},
                      None, lambda: True, 150)
    task = snapshots.tasks["CAM"]
    await snapshots.wait_for("full.jpg", "OTHER")
    waiter = asyncio.create_task(snapshots.wait_for("crop.jpg", "CAM"))
    await asyncio.sleep(0)
    assert not waiter.done() and not task.cancelled()
    release.set()
    await waiter
    await asyncio.sleep(0)
    assert task.done() and not snapshots.pending_names


@pytest.mark.asyncio
async def test_overlay_failure_restores_only_video2(tmp_path, monkeypatch):
    cfg = Config(state_dir=tmp_path)
    cfg.resolve_defaults()
    service = AiPortService(cfg, expected_fingerprint="0" * 64)
    source = SimpleNamespace(running=True, remove_channel=Mock(), set_channel=Mock(), start=Mock())
    cam = PairedCameraState(device_id="020000000001", stream_url="rtsp://127.0.0.1/main", relay=source)
    cam.channels = {"video1": ("recording", "main"), "video2": ("preview", "clean")}
    monkeypatch.setattr(service, "_local_flv_relay", lambda _: source)

    def overlay(**kwargs):
        return SimpleNamespace(restarts=2, start=Mock(), stop=AsyncMock(), set_channel=Mock(),
                               unavailable=kwargs["on_unavailable"])

    monkeypatch.setattr("keystone.aiport.ProtectOverlayRelay", overlay)
    assert await service._start_native_overlay(cam, "preview", "clean")
    active = cam.native_overlay
    active.unavailable()
    for _ in range(5):
        await asyncio.sleep(0)
    assert cam.native_overlay is None and cam.overlay_fallback_reason == "overlay_unavailable"
    assert cam.overlay_restarts == 2 and cam.channels["video1"] == ("recording", "main")
    source.set_channel.assert_called_once_with("video2", "preview", "clean")
    active.stop.assert_awaited_once()


@pytest.mark.asyncio
async def test_osd_observations_require_secure_management_session():
    app = create_status_app(
        lambda: {}, list, management_password="fixture-dashboard-password",
        management_trusted_proxies=["127.0.0.1/32"],
        plate_osd_observations=lambda camera: [{"normalized": "AB1234"}] if camera == "CAM1" else [],
    )
    async with TestClient(TestServer(app)) as client:
        headers = {"X-Forwarded-Proto": "https", "Sec-Fetch-Site": "same-origin"}
        path = "/api/plate-osd/CAM1/observations"
        assert (await client.get(path, headers=headers)).status == 401
        origin = f"https://{client.make_url('/').raw_authority}"
        login = await client.post("/api/management/session", json={"password": "fixture-dashboard-password"},
                                  headers={"Origin": origin, "X-Forwarded-Proto": "https"})
        assert login.status == 200
        cookies = {"keystone_management": login.cookies["keystone_management"].value}
        assert (await client.get(path, headers={**headers, "Sec-Fetch-Site": "cross-site"}, cookies=cookies)).status == 403
        response = await client.get(path, headers=headers, cookies=cookies)
        assert response.status == 200 and response.headers["Cache-Control"] == "no-store"
        assert await response.json() == [{"normalized": "AB1234"}]
        assert (await client.get(path, cookies=cookies)).status == 426
