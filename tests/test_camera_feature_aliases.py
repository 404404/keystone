"""Camera feature settings follow verified MAC/Protect ID bindings."""

from unittest.mock import AsyncMock

import pytest

from keystone.aiport import AiPortService, PairedCameraState
from keystone.config import Config, normalize_camera_id

MAC_A, MAC_B = "020000000001", "020000000002"
ID_A, ID_B = "CAMERAIDA", "CAMERAIDB"


@pytest.fixture
def service(tmp_path):
    config = Config(state_dir=tmp_path)
    config.resolve_defaults()
    return AiPortService(config, expected_fingerprint="0" * 64)


def bind(service):
    service._update_camera_names([{"id": ID_A, "mac": MAC_A}, {"id": ID_B, "mac": MAC_B}])


@pytest.mark.parametrize("key,attribute", [
    ("hdSnapshotsEnabled", "hd_snapshot_cameras"),
    ("protectOverlayEnabled", "protect_overlay_cameras"),
])
def test_feature_alias_precedence_and_isolation(service, key, attribute):
    settings = getattr(service.config.aiport, attribute)
    settings[ID_A] = True
    settings[ID_B] = False
    assert not service._camera_feature_enabled(MAC_A, key)
    bind(service)
    assert service._camera_feature_enabled(MAC_A, key)
    assert not service._camera_feature_enabled(MAC_B, key)
    settings[MAC_A] = False
    assert not service._camera_feature_enabled(MAC_A, key)
    service._analysis_profiles[MAC_A] = {key: True}
    assert service._camera_feature_enabled(MAC_A, key)


def test_osd_alias_fields_and_spatial_settings_are_not_mixed(service):
    service.config.aiport.plate_osd = {
        ID_A: {"enabled": True, "regions": [[0.1, 0.1, 0.3, 0.2]], "source": "analysis",
               "mode": "hybrid", "cooldown": 22},
        ID_B: {"enabled": True, "regions": [[0.6, 0.6, 0.9, 0.8]]},
        MAC_A: {"enabled": False, "regions": [[0.2, 0.3, 0.4, 0.5]]},
    }
    bind(service)
    a = service._plate_osd_config(MAC_A)
    b = service._plate_osd_config(MAC_B)
    assert a["enabled"] is False and a["mode"] == "hybrid" and a["cooldown"] == 22
    assert a["regions"] == [[0.2, 0.3, 0.4, 0.5]] and "source" not in a
    assert b["enabled"] and b["regions"] == [[0.6, 0.6, 0.9, 0.8]]
    del service.config.aiport.plate_osd[MAC_A]
    assert service._plate_osd_config(MAC_A)["source"] == "analysis"


def test_ambiguous_id_does_not_apply_another_camera_roi(service):
    service.config.aiport.plate_osd[ID_A] = {"enabled": True, "regions": [[0.1, 0.1, 0.3, 0.2]]}
    service._update_camera_names([{"id": ID_A, "mac": MAC_A}, {"id": ID_A, "mac": MAC_B}])
    assert not service._plate_osd_config(MAC_A)["enabled"]
    assert not service._plate_osd_config(MAC_B)["enabled"]


@pytest.mark.asyncio
async def test_late_mapping_refresh_and_release_without_reader_restart(service, monkeypatch):
    cam = PairedCameraState(device_id=MAC_A, stream_url="rtsp://127.0.0.1/test")
    service._cameras[MAC_A] = cam
    service.config.aiport.plate_osd[ID_A] = {"enabled": True, "regions": [[0.1, 0.1, 0.3, 0.2]]}
    stop = AsyncMock()
    monkeypatch.setattr(service.plate_osd, "stop", stop)
    generation = cam.analysis_generation
    await service._refresh_protect_camera_names([{"id": ID_A, "mac": MAC_A}])
    assert service._plate_osd_config(MAC_A)["enabled"]
    await service._refresh_protect_camera_names([{"id": ID_A, "mac": MAC_B}])
    assert not service._plate_osd_config(MAC_A)["enabled"]
    assert cam.analysis_generation == generation
    stop.assert_awaited_once_with(MAC_A)
    assert normalize_camera_id(MAC_A) not in service._protect_camera_ids_by_mac


@pytest.mark.asyncio
async def test_rebound_identity_stops_old_optional_work_even_when_settings_match(service, monkeypatch):
    cam = PairedCameraState(device_id=MAC_A, stream_url="rtsp://127.0.0.1/test")
    service._cameras[MAC_A] = cam
    settings = {"enabled": True, "regions": [[0.1, 0.1, 0.3, 0.2]]}
    service.config.aiport.plate_osd = {ID_A: settings, ID_B: settings}
    await service._refresh_protect_camera_names([{"id": ID_A, "mac": MAC_A}])
    osd_stop, snapshot_stop = AsyncMock(), AsyncMock()
    monkeypatch.setattr(service.plate_osd, "stop", osd_stop)
    monkeypatch.setattr(service.hd_snapshots, "stop", snapshot_stop)
    await service._refresh_protect_camera_names([{"id": ID_B, "mac": MAC_A}])
    osd_stop.assert_awaited_once_with(MAC_A)
    snapshot_stop.assert_awaited_once_with(MAC_A)
    assert cam.analysis_generation == 0
