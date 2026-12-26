"""Display names never replace camera identity or restart media pipelines."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from keystone.aiport import AiPortService, PairedCameraState
from keystone.config import Config


async def test_name_resolution_persistence_and_camera_isolation(tmp_path, monkeypatch):
    config = Config(state_dir=tmp_path / "state")
    config.aiport.enabled = True
    config.resolve_defaults()
    service = AiPortService(config, expected_fingerprint="0" * 64, detector=SimpleNamespace())
    first = PairedCameraState(device_id="AABBCCDDEEFF", stream_url="rtsp://127.0.0.1/first")
    second = PairedCameraState(device_id="112233445566", stream_url="rtsp://127.0.0.1/second")
    service._cameras = {first.device_id: first, second.device_id: second}
    service._update_camera_names([
        {"id": "protect-a", "mac": first.device_id, "name": "Entrance"},
        {"id": "protect-b", "mac": second.device_id, "name": "Garage"},
    ])
    assert service.camera_display_name(first.device_id) == ("Entrance", "protect")
    assert service.camera_display_name(second.device_id) == ("Garage", "protect")
    first.analysis_generation = 7
    first.latest_frame = b"unchanged"
    restart = Mock()
    monkeypatch.setattr(service, "_ensure_analyzer", restart)
    result = await service.update_analysis_profile({"deviceId": first.device_id, "name": " 大门 "})
    assert result["readerRestarted"] is False
    assert first.analysis_generation == 7 and first.latest_frame == b"unchanged"
    restart.assert_not_called()
    assert service.camera_display_name(first.device_id) == ("大门", "custom")
    assert service.camera_display_name(second.device_id) == ("Garage", "protect")
    assert service._analysis_profiles[first.device_id]["name"] == "大门"
    await service.update_analysis_profile({"deviceId": first.device_id, "name": None})
    assert service.camera_display_name(first.device_id) == ("Entrance", "protect")
    service._update_camera_names([])
    assert service.camera_display_name(first.device_id) == (first.device_id, "identifier")


@pytest.mark.parametrize("name", ["bad\x00name", "bad\nname", "x" * 65])
async def test_invalid_display_name_is_rejected(tmp_path, name):
    config = Config(state_dir=tmp_path / "state")
    config.aiport.enabled = True
    config.resolve_defaults()
    service = AiPortService(config, expected_fingerprint="0" * 64, detector=SimpleNamespace())
    camera = PairedCameraState(device_id="AABBCCDDEEFF", stream_url="rtsp://127.0.0.1/main")
    service._cameras[camera.device_id] = camera
    with pytest.raises(ValueError, match="name must"):
        await service.update_analysis_profile({"deviceId": camera.device_id, "name": name})


def test_model_fallback_requires_unique_camera_binding(tmp_path):
    config = Config(state_dir=tmp_path / "state")
    config.aiport.enabled = True
    config.resolve_defaults()
    service = AiPortService(config, expected_fingerprint="0" * 64, detector=SimpleNamespace())
    service._update_camera_names([{"id": "protect-a", "mac": "AABBCCDDEEFF", "model": "IPC-400"}])
    assert service.camera_display_name("AABBCCDDEEFF") == ("IPC-400 · EEFF", "model")
    assert service._camera_name("AABBCCDDEEFF") == ""
    service._update_camera_names([
        {"id": "protect-a", "mac": "AABBCCDDEEFF", "model": "IPC-400"},
        {"id": "protect-a", "mac": "112233445566", "model": "IPC-500"},
    ])
    assert service.camera_display_name("AABBCCDDEEFF") == ("AABBCCDDEEFF", "identifier")
    assert service.camera_display_name("112233445566") == ("112233445566", "identifier")


def test_ambiguous_protect_names_do_not_cross_cameras(tmp_path):
    config = Config(state_dir=tmp_path / "state")
    config.aiport.enabled = True
    config.resolve_defaults()
    service = AiPortService(config, expected_fingerprint="0" * 64, detector=SimpleNamespace())
    service._update_camera_names([
        {"id": "protect-a", "mac": "AABBCCDDEEFF", "name": "Entrance"},
        {"id": "protect-a", "mac": "112233445566", "name": "Garage"},
    ])
    assert service.camera_display_name("AABBCCDDEEFF") == ("AABBCCDDEEFF", "identifier")
    assert service.camera_display_name("112233445566") == ("112233445566", "identifier")
