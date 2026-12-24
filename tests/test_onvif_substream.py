"""Tests for ONVIF sub-stream discovery and AI Port substream relay routing."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
import urllib.parse
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from aiohttp import web

from keystone.aiport import AiPortService, PairedCameraState
from keystone.aiport_detector import SmartDetectTracker, SnapshotRingBuffer
from keystone.aiport_flv import FlvStreamRelay, MotionVideoBuffer, VaapiTranscode, build_flv_tag
from keystone.config import Config, load_config
from keystone.ffmpeg_security import ProfileMediaSecurityError
from keystone.onvif_substream import (
    _MAX_SOAP_RESPONSE_BYTES,
    OnvifProfile,
    OnvifProfileStream,
    OnvifSubstream,
    _build_rtsp_url,
    _normalize_endpoint_url,
    _parse_profiles,
    _same_stream_target,
    discover_onvif_profiles,
    discover_onvif_substream,
    profile_view_compatibility,
    profile_view_compatibility_result,
    select_substream_profiles,
)


class _DummyDetector:
    provider = "CPUExecutionProvider"


def test_select_substream_profiles_prefers_best_h264_up_to_720p():
    profiles = [
        OnvifProfile("p1", "H264", 3840, 2160, 15, 8192),
        OnvifProfile("p_hevc", "H265", 1280, 720, 15, 512),
        OnvifProfile("p2", "H264", 1280, 720, 10, 1024),
        OnvifProfile("p3", "H264", 640, 360, 10, 384),
        OnvifProfile("p_mjpeg", "JPEG", 640, 480, 5, 500),
    ]
    selected = select_substream_profiles(profiles, main_width=3840)
    assert [p.token for p in selected] == ["p2", "p3"]


def test_select_substream_profiles_falls_back_to_1080p_if_no_720p():
    profiles = [
        OnvifProfile("p1", "H264", 3840, 2160, 15, 8192),
        OnvifProfile("p2", "H264", 1920, 1080, 15, 2048),
    ]
    selected = select_substream_profiles(profiles, main_width=3840)
    assert [p.token for p in selected] == ["p2"]


def test_select_substream_profiles_empty_when_no_smaller_h264():
    profiles = [
        OnvifProfile("p1", "H264", 1920, 1080, 25, 4096),
        OnvifProfile("p2", "H265", 640, 360, 10, 256),
    ]
    assert select_substream_profiles(profiles, main_width=1920) == []


def test_parse_profile_name_audio_and_reject_dtd():
    xml = (
        '<Envelope><Profiles token="profile-main"><Name>Main</Name>'
        '<VideoSourceConfiguration><SourceToken>source-a</SourceToken></VideoSourceConfiguration>'
        '<VideoEncoderConfiguration><Encoding>H264</Encoding><Resolution><Width>1920</Width>'
        '<Height>1080</Height></Resolution><RateControl><FrameRateLimit>25</FrameRateLimit>'
        '<BitrateLimit>4096</BitrateLimit></RateControl></VideoEncoderConfiguration>'
        '<AudioEncoderConfiguration/></Profiles></Envelope>'
    )
    (profile,) = _parse_profiles(xml)
    assert profile.name == "Main"
    assert profile.source_token == "source-a"
    assert profile.has_audio
    assert (profile.width, profile.height, profile.fps, profile.bitrate_kbps) == (1920, 1080, 25, 4096)

    dtd = '<!DOCTYPE x [<!ENTITY value "expanded">]><Envelope>&value;</Envelope>'
    assert _parse_profiles(dtd) == []


def test_profile_source_token_must_be_explicit_and_view_mapping_must_be_proven():
    no_source = (
        '<Envelope><Profiles token="p"><VideoSourceConfiguration token="cfg">'
        '<Name>main</Name></VideoSourceConfiguration><VideoEncoderConfiguration>'
        '<Encoding>H264</Encoding><Resolution><Width>1920</Width><Height>1080</Height>'
        '</Resolution></VideoEncoderConfiguration></Profiles></Envelope>'
    )
    (profile,) = _parse_profiles(no_source)
    assert profile.source_token == ""
    assert profile.source_config_token == "cfg"

    paired = OnvifProfile(
        "main", "H264", 1920, 1080, 25, 4096, "source-a", source_config_token="cfg-a",
        source_bounds=(0, 0, 1920, 1080), source_rotation=0, source_mirror="none",
    )
    same_view = OnvifProfile(
        "sub", "H264", 1280, 720, 15, 1024, "source-a", source_config_token="cfg-b",
        source_bounds=(0, 0, 1920, 1080), source_rotation=0, source_mirror="none",
    )
    mismatched_aspect = OnvifProfile("wide", "H264", 1280, 600, 15, 1024, "source-a", source_config_token="cfg-a")
    unknown_view = OnvifProfile("unknown", "H264", 1280, 720, 15, 1024, "source-a")
    assert profile_view_compatibility(same_view, paired) is True
    assert profile_view_compatibility(mismatched_aspect, paired) is False
    assert profile_view_compatibility(unknown_view, paired) is None


@pytest.mark.parametrize("change", [
    {"source_bounds": (10, 0, 1910, 1080)},
    {"source_rotation": 90},
    {"source_mirror": "on"},
])
def test_shared_source_configuration_cannot_override_conflicting_view(change):
    paired = OnvifProfile("main", "H264", 1920, 1080, 25, 4096, "source-a",
                          source_config_token="cfg-a", source_bounds=(0, 0, 1920, 1080),
                          source_rotation=0, source_mirror="off")
    candidate = replace(paired, token="sub", width=640, height=360, **change)
    assert profile_view_compatibility_result(candidate, paired) == (False, "source_view_mismatch")


def test_profile_view_compatibility_uses_observed_display_aspect_for_anamorphic_streams():
    paired = OnvifProfile(
        "main", "H264", 1920, 1080, 25, 4096, "source-a", source_config_token="cfg-a"
    )
    anamorphic = OnvifProfile(
        "sub", "H264", 704, 576, 15, 1024, "source-a", source_config_token="cfg-a"
    )
    assert profile_view_compatibility(
        anamorphic,
        paired,
        {"displayAspectRatio": "16:9", "sampleAspectRatio": "32:22"},
        {"displayAspectRatio": "16:9", "sampleAspectRatio": "1:1"},
    ) is True
    compatible, reason = profile_view_compatibility_result(
        anamorphic,
        paired,
        {"displayAspectRatio": "4:3"},
        {"displayAspectRatio": "16:9"},
    )
    assert compatible is False
    assert reason == "display_aspect_mismatch"


async def test_discover_profiles_keeps_only_the_paired_physical_source():
    async def handle_device(request: web.Request) -> web.Response:
        body = await request.text()
        assert "GetServices" in body
        xml = (
            '<Envelope><GetServicesResponse><Service>'
            '<Namespace>http://www.onvif.org/ver10/media/wsdl</Namespace>'
            f'<XAddr>http://127.0.0.1:{request.url.port}/onvif/media</XAddr>'
            '</Service></GetServicesResponse></Envelope>'
        )
        return web.Response(text=xml)

    async def handle_media(request: web.Request) -> web.Response:
        body = await request.text()
        if "GetProfiles" in body:
            return web.Response(text=(
                '<Envelope><GetProfilesResponse>'
                '<Profiles token="paired"><Name>Paired main</Name><VideoSourceConfiguration><SourceToken>A</SourceToken></VideoSourceConfiguration>'
                '<VideoEncoderConfiguration><Encoding>H264</Encoding><Resolution><Width>1920</Width><Height>1080</Height></Resolution></VideoEncoderConfiguration></Profiles>'
                '<Profiles token="sub-a"><Name>Camera A sub</Name><VideoSourceConfiguration><SourceToken>A</SourceToken></VideoSourceConfiguration>'
                '<VideoEncoderConfiguration><Encoding>H264</Encoding><Resolution><Width>640</Width><Height>360</Height></Resolution></VideoEncoderConfiguration></Profiles>'
                '<Profiles token="other"><Name>Camera B</Name><VideoSourceConfiguration><SourceToken>B</SourceToken></VideoSourceConfiguration>'
                '<VideoEncoderConfiguration><Encoding>H264</Encoding><Resolution><Width>640</Width><Height>360</Height></Resolution></VideoEncoderConfiguration></Profiles>'
                '</GetProfilesResponse></Envelope>'
            ))
        token = next((value for value in ("paired", "sub-a", "other") if value in body), "")
        path = {"paired": "main", "sub-a": "sub-a", "other": "camera-b"}.get(token)
        return web.Response(text=(
            f'<Envelope><GetStreamUriResponse><MediaUri><Uri>rtsp://127.0.0.1:554/{path}</Uri>'
            '</MediaUri></GetStreamUriResponse></Envelope>'
        ))

    app = web.Application()
    app.router.add_post("/onvif/device_service", handle_device)
    app.router.add_post("/onvif/media", handle_media)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    try:
        profiles = await discover_onvif_profiles(
            "rtsp://user:fixture-secret@127.0.0.1:554/main",
            ports=(port,),
        )
    finally:
        await runner.cleanup()

    assert [p.profile.token for p in profiles] == ["paired", "sub-a"]
    assert [p.profile.name for p in profiles] == ["Paired main", "Camera A sub"]
    assert profiles[0].matches_paired_stream
    assert not profiles[1].matches_paired_stream
    assert all(p.profile.source_token == "A" for p in profiles)
    assert "fixture-secret" not in repr(profiles)


async def test_profile_refresh_keeps_analyzer_input_and_hides_rtsp_uri(tmp_path: Path, monkeypatch):
    cfg = Config(state_dir=tmp_path / "state")
    cfg.aiport.enabled = True
    cfg.resolve_defaults()
    svc = AiPortService(cfg, expected_fingerprint="0" * 64, detector=_DummyDetector())  # type: ignore[arg-type]
    stream_url = "rtsp://user:fixture-secret@127.0.0.1:554/main"
    relay = FlvStreamRelay(ffmpeg_path="ffmpeg", device_id="CAM_PROFILE", rtsp_url=stream_url)
    cam = PairedCameraState(device_id="CAM_PROFILE", stream_url=stream_url, width=3840, height=2160, fps=15)
    cam.relay = relay
    analyzer = asyncio.create_task(asyncio.sleep(60))
    cam.analyzer_task = analyzer
    svc._cameras[cam.device_id] = cam
    profile = OnvifProfileStream(
        OnvifProfile("profile-low", "H264", 640, 360, 10, 512, "source-1", "Low", False),
        "rtsp://user:fixture-secret@127.0.0.1:554/low",
    )
    probe_observed_at = "2026-12-10T01:02:03+00:00"
    monkeypatch.setattr("keystone.aiport.discover_onvif_profiles", AsyncMock(return_value=[profile]))
    monkeypatch.setattr("keystone.aiport.resolve_ffprobe", lambda _path: "/usr/bin/ffprobe")
    monkeypatch.setattr(
        "keystone.aiport.verify_rtsp_profile_transport",
        AsyncMock(return_value={"status": "not_observed", "transport": "tcp"}),
    )
    monkeypatch.setattr(
        "keystone.aiport.probe_paired_relay",
        AsyncMock(
            return_value={
                "codec": "h264",
                "width": 3840,
                "height": 2160,
                "fps": 14.8,
                "bitrateKbps": 6200.0,
                "observedAt": probe_observed_at,
            }
        ),
    )

    try:
        assert await svc.refresh_onvif_profiles(cam.device_id)
        status = svc.status()["pairedCameras"][0]
        encoded = json.dumps(status)
        assert "fixture-secret" not in encoded
        assert "rtsp://" not in encoded
        assert status["profileDiscovery"]["protectDeclared"]["width"] == 3840
        assert status["profileDiscovery"]["observedPaired"]["width"] == 3840
        assert status["profileDiscovery"]["profiles"][0]["observed"] is None
        assert status["analysisStream"]["schemaVersion"] == 1
        assert status["analysisStream"]["profileDiscoveryStatus"] == "partial"
        assert status["analysisStream"]["observed"] is not None
        assert status["analysisStream"]["observedAt"] == probe_observed_at
        assert status["analysisStream"]["profileDiscoveryTimestamp"] is not None
        assert (
            status["analysisStream"]["profileDiscoveryTimestamp"]
            == status["profileDiscovery"]["lastRefresh"]
        )
        assert status["analysisStream"]["profileDiscoveryTimestamp"] != probe_observed_at
        assert status["analysisStream"]["availableProfiles"][0]["observed"] is None
        assert status["analysisStream"]["availableProfiles"][0]["observedAt"] is None
        assert "profileToken" not in status["analysisStream"]["availableProfiles"][0]

        active_reader_observed_at = "2026-12-10T01:03:04+00:00"
        relay.input_observed = {
            "source": "active_rtsp_reader",
            "codec": "h264",
            "width": 3840,
            "height": 2160,
            "fps": 14.8,
            "observedAt": active_reader_observed_at,
        }
        cam.analysis_reader_process = SimpleNamespace(returncode=None, pid=123)
        cam.analysis_reader_input_mode = "shared_flv"
        cam.analysis_reader_analysis_generation = cam.analysis_generation
        status = svc.status()["pairedCameras"][0]
        assert status["analysisStream"]["observedAt"] == active_reader_observed_at
        assert status["analysisStream"]["observedSource"] == "paired_rtsp_reader"
        assert (
            status["analysisStream"]["observedAt"]
            != status["analysisStream"]["profileDiscoveryTimestamp"]
        )
        assert cam.stream_url == stream_url
        assert cam.relay is relay
        assert cam.analyzer_task is analyzer
    finally:
        analyzer.cancel()
        await asyncio.gather(analyzer, return_exceptions=True)


def _paired_and_minor_profiles() -> tuple[OnvifProfileStream, OnvifProfileStream]:
    source_bounds = (0, 0, 2560, 1440)
    paired = OnvifProfileStream(
        OnvifProfile(
            "paired", "H264", 2560, 1440, 25, 8192, "source-a", "Main", False,
            source_config_token="source-config-a", source_bounds=source_bounds,
        ),
        "rtsp://fixture-user:fixture-secret@192.0.2.10/paired",
        matches_paired_stream=True,
        observed={
            "codec": "h264", "width": 2560, "height": 1440, "fps": 25.0,
            "observedAt": "2026-12-14T00:00:00+00:00",
        },
        playback={
            "status": "playable", "probeComplete": True, "decodedFrames": 2,
        },
        view_compatible=True,
    )
    minor = OnvifProfileStream(
        OnvifProfile(
            "minor", "H264", 640, 360, 1, 512, "source-a", "Minor", False,
            source_config_token="source-config-a", source_bounds=source_bounds,
        ),
        "rtsp://fixture-user:fixture-secret@192.0.2.10/minor",
        observed={
            "codec": "hevc", "width": 640, "height": 360, "fps": 0.8,
            "observedAt": "2026-12-14T00:00:01+00:00",
        },
        playback={
            "status": "playable", "probeComplete": True, "decodedFrames": 2,
        },
        view_compatible=True,
    )
    return paired, minor


@pytest.mark.parametrize(
    ("probe_width", "expected_status", "expected_reason"),
    [(2560, "playable", None), (640, "incompatible", "profile_resolution_mismatch")],
)
async def test_paired_profile_verifies_direct_rtsp_when_shared_probe_is_unavailable(
    tmp_path, monkeypatch, probe_width, expected_status, expected_reason
):
    cfg = Config(state_dir=tmp_path / "state")
    cfg.aiport.enabled = True
    cfg.resolve_defaults()
    svc = AiPortService(cfg, expected_fingerprint="0" * 64, detector=_DummyDetector())
    paired, minor = _paired_and_minor_profiles()
    cam = PairedCameraState(device_id="CAM_PAIRED", stream_url=paired.rtsp_url)
    cam.relay = SimpleNamespace(running=True, unavailable=False, avc_incompatible=False)
    svc._cameras[cam.device_id] = cam
    monkeypatch.setattr("keystone.aiport.discover_onvif_profiles", AsyncMock(return_value=[paired, minor]))
    monkeypatch.setattr("keystone.aiport.resolve_ffprobe", lambda _path: "/usr/bin/ffprobe")
    monkeypatch.setattr("keystone.aiport.probe_paired_relay", AsyncMock(return_value=None))
    async def verify(_probe, _ffmpeg, url, **_kwargs):
        observed = (
            {**paired.observed, "width": probe_width}
            if url == paired.rtsp_url else minor.observed
        )
        return {"status": "playable", "probeComplete": True, "decodedFrames": 2, "observed": observed}

    probe = AsyncMock(side_effect=verify)
    monkeypatch.setattr("keystone.aiport.verify_rtsp_profile_transport", probe)
    assert await svc.refresh_onvif_profiles(cam.device_id, trigger="manual")
    refreshed = next(item for item in cam.profile_catalog if item.matches_paired_stream)
    assert refreshed.playback["status"] == expected_status
    assert refreshed.playback.get("reason") == expected_reason
    assert refreshed.observed["width"] == probe_width
    assert any(call.args[2] == paired.rtsp_url for call in probe.await_args_list)
    assert svc._profile_eligibility_reason(cam, refreshed) == expected_reason
    assert cam.stream_url == paired.rtsp_url


async def test_profile_refresh_serializes_direct_probes_for_one_camera(tmp_path, monkeypatch):
    cfg = Config(state_dir=tmp_path / "state")
    cfg.aiport.enabled = True
    cfg.resolve_defaults()
    svc = AiPortService(cfg, expected_fingerprint="0" * 64, detector=_DummyDetector())
    paired, minor = _paired_and_minor_profiles()
    cam = PairedCameraState(device_id="CAM_PAIRED", stream_url=paired.rtsp_url)
    cam.relay = SimpleNamespace(running=True, unavailable=False, avc_incompatible=False)
    svc._cameras[cam.device_id] = cam
    monkeypatch.setattr("keystone.aiport.discover_onvif_profiles", AsyncMock(return_value=[paired, minor]))
    monkeypatch.setattr("keystone.aiport.resolve_ffprobe", lambda _path: "/usr/bin/ffprobe")
    monkeypatch.setattr("keystone.aiport.probe_paired_relay", AsyncMock(return_value=None))
    active = peak = 0

    async def verify(_probe, _ffmpeg, url, **_kwargs):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        try:
            await asyncio.sleep(0)
            observed = paired.observed if url == paired.rtsp_url else minor.observed
            return {"status": "playable", "decodedFrames": 2, "observed": observed}
        finally:
            active -= 1

    monkeypatch.setattr("keystone.aiport.verify_rtsp_profile_transport", verify)
    assert await svc.refresh_onvif_profiles(cam.device_id, trigger="restore")
    assert peak == 1
    assert all(item.playback["status"] == "playable" for item in cam.profile_catalog)


@pytest.mark.parametrize("failure", ["exception", "failed", "timeout"])
async def test_failed_profile_revalidation_preserves_old_evidence_as_ineligible_cache(
    tmp_path: Path, monkeypatch, failure: str
):
    cfg = Config(state_dir=tmp_path / "state")
    cfg.aiport.enabled = True
    cfg.resolve_defaults()
    svc = AiPortService(cfg, expected_fingerprint="0" * 64, detector=_DummyDetector())  # type: ignore[arg-type]
    paired, minor = _paired_and_minor_profiles()
    stream_url = paired.rtsp_url
    cam = PairedCameraState(device_id="CAM_STALE", stream_url=stream_url)
    cam.profile_catalog = [paired, minor]
    cam.profile_observed_paired = paired.observed
    cam.relay = SimpleNamespace(running=True, unavailable=False, avc_incompatible=False)
    svc._cameras[cam.device_id] = cam
    monkeypatch.setattr(
        "keystone.aiport.discover_onvif_profiles", AsyncMock(return_value=[paired, minor])
    )
    monkeypatch.setattr("keystone.aiport.resolve_ffprobe", lambda _path: "/usr/bin/ffprobe")
    monkeypatch.setattr(
        "keystone.aiport.probe_paired_relay", AsyncMock(return_value=paired.observed)
    )
    probe = (
        AsyncMock(side_effect=RuntimeError("synthetic probe failure"))
        if failure == "exception"
        else AsyncMock(return_value={
            "status": "failed" if failure == "failed" else "not_observed",
            "reason": "probe_failed" if failure == "failed" else "probe_timeout",
            "probeStage": "ffprobe_count_frames",
            "probeExitCode": 1 if failure == "failed" else None,
        })
    )
    monkeypatch.setattr("keystone.aiport.verify_rtsp_profile_transport", probe)

    assert await svc.refresh_onvif_profiles(cam.device_id, trigger="manual")

    refreshed = next(item for item in cam.profile_catalog if item.profile.token == "minor")
    assert refreshed.observed == minor.observed
    assert refreshed.playback["status"] == ("failed" if failure == "failed" else "not_observed")
    if failure != "exception":
        assert refreshed.playback["reason"] == ("probe_failed" if failure == "failed" else "probe_timeout")
        assert refreshed.playback["probeStage"] == "ffprobe_count_frames"
    assert refreshed.playback["cachedStatus"] == "playable"
    assert refreshed.playback["cachedEvidenceStale"] is True
    assert refreshed.playback["cachedObservedAt"] == minor.observed["observedAt"]
    assert svc._profile_eligibility_reason(cam, refreshed) == "media_evidence_stale"
    assert cam.profile_discovery_status == "partial"
    assert cam.profile_catalog_stale is False
    cam.profile_last_attempt_mono = 0
    svc._profile_global_last_attempt_mono = 0
    assert await svc.refresh_onvif_profiles(cam.device_id, trigger="scheduled")
    repeated = next(item for item in cam.profile_catalog if item.profile.token == "minor")
    assert repeated.observed == minor.observed
    assert repeated.playback["cachedEvidenceStale"] is True


@pytest.mark.parametrize("runtime_changed", [False, True])
async def test_active_profile_probe_failure_only_blocks_changed_runtime(
    tmp_path: Path, monkeypatch, runtime_changed: bool
):
    cfg = Config(state_dir=tmp_path / "state")
    cfg.aiport.enabled = True
    cfg.resolve_defaults()
    svc = AiPortService(cfg, expected_fingerprint="0" * 64, detector=_DummyDetector())
    paired, minor = _paired_and_minor_profiles()
    cam = PairedCameraState(device_id="CAM_ACTIVE", stream_url=paired.rtsp_url)
    cam.profile_catalog = [paired, minor]
    cam.analysis_mode = "profile"
    cam.analysis_profile_token = minor.profile.token
    cam.analysis_source_token = minor.profile.source_token
    cam.analysis_source_config_token = minor.profile.source_config_token
    cam.analysis_generation = 7
    cam.analysis_reader_generation = 3
    cam.analysis_reader_input_observed = {
        **minor.observed,
        "width": 320 if runtime_changed else 640,
        "profileMatched": True,
        "readerGeneration": 3,
        "analysisGeneration": 7,
    }
    svc._cameras[cam.device_id] = cam
    monkeypatch.setattr(svc, "_analysis_profile_is_active", lambda *_args: True)
    monkeypatch.setattr("keystone.aiport.discover_onvif_profiles", AsyncMock(return_value=[paired, minor]))
    monkeypatch.setattr("keystone.aiport.resolve_ffprobe", lambda _path: "/usr/bin/ffprobe")
    monkeypatch.setattr("keystone.aiport.probe_paired_relay", AsyncMock(return_value=paired.observed))
    monkeypatch.setattr(
        "keystone.aiport.verify_rtsp_profile_transport",
        AsyncMock(return_value={"status": "failed", "reason": "probe_failed"}),
    )
    analyzer = cam.analyzer_task = asyncio.create_task(asyncio.sleep(60))
    try:
        assert await svc.refresh_onvif_profiles(cam.device_id)
        assert cam.analysis_blocked is runtime_changed
        assert cam.analysis_generation == (8 if runtime_changed else 7)
        refreshed = next(item for item in cam.profile_catalog if item.profile.token == "minor")
        assert refreshed.playback["cachedEvidenceStale"] is True
        assert svc._profile_eligibility_reason(cam, refreshed) == "media_evidence_stale"
    finally:
        analyzer.cancel()
        await asyncio.gather(analyzer, return_exceptions=True)


async def test_failed_onvif_refresh_blocks_cached_profile_selection(tmp_path: Path, monkeypatch):
    cfg = Config(state_dir=tmp_path / "state")
    cfg.aiport.enabled = True
    cfg.resolve_defaults()
    svc = AiPortService(cfg, expected_fingerprint="0" * 64, detector=_DummyDetector())  # type: ignore[arg-type]
    paired, minor = _paired_and_minor_profiles()
    cam = PairedCameraState(device_id="CAM_STALE_CATALOG", stream_url=paired.rtsp_url)
    cam.profile_catalog = [paired, minor]
    cam.analysis_generation = 7
    svc._cameras[cam.device_id] = cam
    monkeypatch.setattr(
        "keystone.aiport.discover_onvif_profiles",
        AsyncMock(side_effect=RuntimeError("synthetic ONVIF outage")),
    )

    assert await svc.refresh_onvif_profiles(cam.device_id, trigger="scheduled") is False
    assert cam.profile_catalog_stale is True
    assert cam.analysis_generation == 7
    assert svc._profile_eligibility_reason(cam, minor) == "profile_catalog_stale"
    with pytest.raises(ValueError, match="profile_catalog_stale"):
        await svc.update_analysis_profile({"deviceId": cam.device_id, "profileToken": minor.profile.token})
    assert cam.analysis_generation == 7


async def test_unchanged_periodic_refresh_reuses_evidence_without_restarting_analysis(
    tmp_path: Path, monkeypatch
):
    cfg = Config(state_dir=tmp_path / "state")
    cfg.aiport.enabled = True
    cfg.resolve_defaults()
    svc = AiPortService(cfg, expected_fingerprint="0" * 64, detector=_DummyDetector())  # type: ignore[arg-type]
    paired, minor = _paired_and_minor_profiles()
    cam = PairedCameraState(device_id="CAM_UNCHANGED", stream_url=paired.rtsp_url)
    cam.profile_catalog = [paired, minor]
    cam.profile_observed_paired = paired.observed
    cam.analysis_generation = 12
    analyzer = asyncio.create_task(asyncio.sleep(60))
    cam.analyzer_task = analyzer
    svc._cameras[cam.device_id] = cam
    discover = AsyncMock(return_value=[paired, minor])
    verify = AsyncMock()
    probe_paired = AsyncMock()
    monkeypatch.setattr("keystone.aiport.discover_onvif_profiles", discover)
    monkeypatch.setattr("keystone.aiport.resolve_ffprobe", lambda _path: "/usr/bin/ffprobe")
    monkeypatch.setattr("keystone.aiport.verify_rtsp_profile_transport", verify)
    monkeypatch.setattr("keystone.aiport.probe_paired_relay", probe_paired)

    try:
        assert await svc.refresh_onvif_profiles(
            cam.device_id, verify_all=False, trigger="scheduled"
        )
        assert discover.await_count == 1
        verify.assert_not_awaited()
        probe_paired.assert_not_awaited()
        assert cam.analysis_generation == 12
        assert cam.analyzer_task is analyzer
        assert cam.analysis_relay is None
        assert next(item for item in cam.profile_catalog if item.profile.token == "minor").playback == minor.playback
    finally:
        analyzer.cancel()
        await asyncio.gather(analyzer, return_exceptions=True)


async def test_pairing_starts_one_nonblocking_startup_profile_discovery(
    tmp_path: Path, monkeypatch
):
    cfg = Config(state_dir=tmp_path / "state")
    cfg.aiport.enabled = True
    cfg.aiport.automatic_profile_refresh = False
    cfg.resolve_defaults()
    svc = AiPortService(cfg, expected_fingerprint="0" * 64, detector=_DummyDetector())  # type: ignore[arg-type]
    cam = PairedCameraState(
        device_id="CAM_STARTUP_DISCOVERY",
        stream_url="rtsp://fixture-user:fixture-secret@192.0.2.10/paired",
    )
    svc._cameras[cam.device_id] = cam
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def discover(_url: str) -> list[OnvifProfileStream]:
        nonlocal calls
        calls += 1
        entered.set()
        await release.wait()
        return []

    monkeypatch.setattr("keystone.aiport.discover_onvif_profiles", discover)
    monkeypatch.setattr("keystone.aiport.resolve_ffprobe", lambda _path: None)
    svc._profile_refresh_schedule_sequence = 3
    svc._ensure_profile_refresh_supervisor(cam)
    task = cam.profile_auto_refresh_task
    assert task is not None
    try:
        await asyncio.wait_for(entered.wait(), timeout=1.0)
        # Status remains available while ONVIF discovery is waiting on its independent task.
        assert svc.status()["pairedCameras"][0]["profileDiscovery"]["status"] == "discovering"
        assert calls == 1
        release.set()
        await asyncio.wait_for(task, timeout=1.0)
        assert cam.profile_discovery_status == "no_verified_profiles"
    finally:
        release.set()
        if cam.profile_auto_refresh_task is not None:
            cam.profile_auto_refresh_task.cancel()
            await asyncio.gather(cam.profile_auto_refresh_task, return_exceptions=True)
        await svc._stop_camera_pipelines(cam)


async def test_manual_profile_refresh_coalesces_with_existing_refresh(tmp_path: Path, monkeypatch):
    cfg = Config(state_dir=tmp_path / "state")
    cfg.aiport.enabled = True
    cfg.resolve_defaults()
    svc = AiPortService(cfg, expected_fingerprint="0" * 64, detector=_DummyDetector())  # type: ignore[arg-type]
    cam = PairedCameraState(
        device_id="CAM_REFRESH_COALESCE",
        stream_url="rtsp://fixture-user:fixture-secret@192.0.2.10/paired",
    )
    svc._cameras[cam.device_id] = cam
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def discover(_url: str) -> list[OnvifProfileStream]:
        nonlocal calls
        calls += 1
        entered.set()
        await release.wait()
        return []

    monkeypatch.setattr("keystone.aiport.discover_onvif_profiles", discover)
    monkeypatch.setattr("keystone.aiport.resolve_ffprobe", lambda _path: None)
    try:
        assert svc.schedule_onvif_profile_refresh(cam.device_id)
        task = cam.profile_refresh_task
        assert task is not None
        await asyncio.wait_for(entered.wait(), timeout=1.0)
        assert svc.schedule_onvif_profile_refresh(cam.device_id)
        assert cam.profile_discovery_status == "discovering"
        assert calls == 1
        release.set()
        await asyncio.wait_for(task, timeout=1.0)
        assert calls == 1
    finally:
        release.set()
        await svc._stop_camera_pipelines(cam)


async def test_paired_profile_does_not_report_unknown_shared_relay_media_as_zero(tmp_path, monkeypatch):
    cfg = Config(state_dir=tmp_path / "state")
    cfg.aiport.enabled = True
    cfg.resolve_defaults()
    svc = AiPortService(cfg, expected_fingerprint="0" * 64, detector=_DummyDetector())  # type: ignore[arg-type]
    stream_url = "rtsp://fixture-user:fixture-secret@192.0.2.10/main"
    paired_profile = OnvifProfile(
        "paired", "H264", 2560, 1440, 25, 8192, "source-1", "Main", False,
        source_config_token="source-config-1",
    )
    cam = PairedCameraState(device_id="CAM_PROFILE", stream_url=stream_url)
    cam.analysis_mode = "follow_protect"
    cam.analysis_generation = 4
    cam.analysis_reader_analysis_generation = 4
    cam.analysis_reader_input_mode = "direct_rtsp"
    cam.analysis_reader_current_run_frames = 11
    cam.relay = SimpleNamespace(
        running=False,
        unavailable=False,
        avc_incompatible=True,
        last_error=None,
        restarts=0,
        channel_status=lambda: {},
        bytes_sent=0,
    )
    svc._cameras[cam.device_id] = cam
    option = OnvifProfileStream(paired_profile, stream_url, matches_paired_stream=True)
    monkeypatch.setattr("keystone.aiport.discover_onvif_profiles", AsyncMock(return_value=[option]))
    monkeypatch.setattr("keystone.aiport.resolve_ffprobe", lambda _path: "/usr/bin/ffprobe")
    monkeypatch.setattr("keystone.aiport.probe_paired_relay", AsyncMock(return_value=None))
    monkeypatch.setattr("keystone.aiport.verify_rtsp_profile_transport", AsyncMock(return_value={
        "status": "not_observed", "reason": "probe_timeout", "decodedFrames": None,
        "mediaPackets": None, "keyFrameObserved": None,
    }))

    assert await svc.refresh_onvif_profiles(cam.device_id)
    profile = svc.status()["pairedCameras"][0]["profileDiscovery"]["profiles"][0]

    assert profile["status"] == "not_observed"
    assert profile["playable"] is False
    assert profile["eligibilityReason"] == "probe_timeout"
    assert profile["playback"]["mediaPackets"] is None
    assert profile["playback"]["keyFrameObserved"] is None
    assert profile["playback"]["decodedFrames"] is None
    analysis_stream = svc.status()["pairedCameras"][0]["analysisStream"]
    assert analysis_stream["readerInputMode"] == "direct_rtsp"
    assert analysis_stream["readerCurrentGenerationFrameCount"] == 11


async def test_paired_profile_reports_zero_only_after_a_complete_zero_frame_probe(tmp_path, monkeypatch):
    cfg = Config(state_dir=tmp_path / "state")
    cfg.aiport.enabled = True
    cfg.resolve_defaults()
    svc = AiPortService(cfg, expected_fingerprint="0" * 64, detector=_DummyDetector())  # type: ignore[arg-type]
    stream_url = "rtsp://fixture-user:fixture-secret@192.0.2.10/main"
    paired_profile = OnvifProfile(
        "paired", "H264", 2560, 1440, 25, 8192, "source-1", "Main", False,
        source_config_token="source-config-1",
    )
    cam = PairedCameraState(device_id="CAM_PROFILE", stream_url=stream_url)
    cam.relay = SimpleNamespace(
        running=True,
        unavailable=False,
        avc_incompatible=False,
        restarts=0,
        channel_status=lambda: {},
        bytes_sent=0,
    )
    svc._cameras[cam.device_id] = cam
    option = OnvifProfileStream(paired_profile, stream_url, matches_paired_stream=True)
    monkeypatch.setattr("keystone.aiport.discover_onvif_profiles", AsyncMock(return_value=[option]))
    monkeypatch.setattr("keystone.aiport.resolve_ffprobe", lambda _path: "/usr/bin/ffprobe")
    monkeypatch.setattr(
        "keystone.aiport.probe_paired_relay",
        AsyncMock(return_value={
            "decodedFrames": 0,
            "mediaPackets": 0,
            "keyFrameObserved": False,
        }),
    )
    monkeypatch.setattr("keystone.aiport.verify_rtsp_profile_transport", AsyncMock(return_value={
        "status": "not_observed", "reason": "no_decoded_frame", "probeComplete": True,
        "decodedFrames": 0, "mediaPackets": 0, "keyFrameObserved": False,
    }))

    assert await svc.refresh_onvif_profiles(cam.device_id)
    profile = svc.status()["pairedCameras"][0]["profileDiscovery"]["profiles"][0]

    assert profile["status"] == "not_observed"
    assert profile["eligibilityReason"] == "no_decoded_frame"
    assert profile["playback"]["probeComplete"] is True
    assert profile["playback"]["mediaPackets"] == 0
    assert profile["playback"]["keyFrameObserved"] is False
    assert profile["playback"]["decodedFrames"] == 0


async def test_analysis_profile_selection_persists_binding_without_changing_protect_route(tmp_path, monkeypatch):
    cfg = Config(state_dir=tmp_path / "state")
    cfg.aiport.enabled = True
    cfg.resolve_defaults()
    svc = AiPortService(cfg, expected_fingerprint="0" * 64, detector=_DummyDetector())  # type: ignore[arg-type]
    stream_url = "rtsp://fixture-user:fixture-secret@127.0.0.1:554/main"
    paired_relay = FlvStreamRelay(ffmpeg_path="ffmpeg", device_id="CAM_PROFILE", rtsp_url=stream_url)
    cam = PairedCameraState(device_id="CAM_PROFILE", stream_url=stream_url, relay=paired_relay)
    cam.profile_catalog = [
        OnvifProfileStream(
            OnvifProfile(
                "profile-main", "H264", 1920, 1080, 25, 4096,
                source_token="source-camera", name="Paired main", source_config_token="source-config",
            ),
            stream_url,
            matches_paired_stream=True,
            observed={"codec": "h264", "width": 1920, "height": 1080, "fps": 25},
            playback={"status": "playable", "decodedFrames": 1},
            view_compatible=True,
        ),
    ]
    svc._cameras[cam.device_id] = cam

    def activate_analysis(_cam):
        cam.analysis_status = "active"
        cam.latest_frame_at = 1.0
        cam.analysis_consumer_last_completed_mono = 1.0
        cam.analysis_reader_input_id = svc._media_input_id(svc._analysis_stream_url(cam))
        cam.analysis_reader_input_observed = {"codec": "h264", "width": 1920, "height": 1080}
        cam.analysis_reader_process = SimpleNamespace(returncode=None, pid=123)
        cam.analysis_reader_analysis_generation = cam.analysis_generation
        cam.analysis_ready_event.set()

    monkeypatch.setattr(svc, "_ensure_analyzer", activate_analysis)

    result = await svc.update_analysis_profile(
        {"deviceId": cam.device_id, "profileToken": "profile-main", "detectFps": 8, "maxWidth": 640}
    )

    assert result["ok"] is True
    assert cam.analysis_mode == "profile"
    assert cam.analysis_profile_token == "profile-main"
    assert cam.analysis_relay is None  # The paired reader is shared for the same input.
    assert cam.stream_url == stream_url
    assert cam.relay is paired_relay
    status = svc._analysis_stream_status(cam, 0)
    assert status["activeAnalysisStream"] is None
    assert status["activeAnalysisProfile"] is None
    cam.analysis_status = "active"
    cam.latest_frame_at = 1.0
    cam.analysis_consumer_last_completed_mono = 1.0
    paired_relay.running = True
    cam.analysis_reader_process = SimpleNamespace(returncode=None, pid=123)
    cam.analyzer_task = SimpleNamespace(done=lambda: False)
    cam.analysis_generation = 7
    cam.analysis_reader_analysis_generation = 7
    status = svc._analysis_stream_status(cam, 2.0)
    assert status["activeAnalysisStream"] == "onvif_profile"
    assert status["analysisGeneration"] == 7
    assert status["readerAnalysisGeneration"] == 7
    assert status["activeAnalysisProfile"] == svc._analysis_profile_id(cam, cam.profile_catalog[0])
    assert status["readerRunning"] is True
    setting = svc._analysis_profile_path.read_text(encoding="utf-8")
    assert "profile-main" in setting and "source-camera" in setting
    assert "fixture-secret" not in setting and "rtsp://" not in setting
    assert svc._analysis_profile_path.stat().st_mode & 0o777 == 0o600


async def test_analysis_status_requires_live_reader_and_fresh_frame_not_shared_relay(tmp_path):
    cfg = Config(state_dir=tmp_path / "state")
    cfg.aiport.enabled = True
    cfg.resolve_defaults()
    svc = AiPortService(cfg, expected_fingerprint="0" * 64, detector=_DummyDetector())  # type: ignore[arg-type]
    relay = FlvStreamRelay(ffmpeg_path="ffmpeg", device_id="CAM_PROFILE", rtsp_url="rtsp://127.0.0.1/main")
    cam = PairedCameraState(device_id="CAM_PROFILE", stream_url=relay.rtsp_url, relay=relay)
    svc._cameras[cam.device_id] = cam
    cam.analysis_status = "active"
    cam.latest_frame_at = 100.0
    cam.analysis_consumer_last_completed_mono = 100.0
    relay.running = True

    status = svc._analysis_stream_status(cam, 101.0)
    assert status["readerRunning"] is False
    assert status["activeAnalysisStream"] is None
    assert status["status"] == "stopped"

    cam.analysis_reader_process = SimpleNamespace(returncode=None, pid=320)
    status = svc._analysis_stream_status(cam, 101.0)
    assert status["readerRunning"] is True
    assert status["readerTaskRunning"] is False
    assert status["status"] == "failed"
    assert status["statusReason"] == "reader_task_stopped"

    cam.analyzer_task = SimpleNamespace(done=lambda: False)
    cam.analysis_reader_process = SimpleNamespace(returncode=None, pid=321)
    cam.analysis_reader_last_failure = "reader_read_timeout"
    status = svc._analysis_stream_status(cam, 101.0)
    assert status["readerRunning"] is True
    assert status["status"] == "active"
    assert status["statusReason"] is None
    assert status["failure"] is None
    assert status["readerLastFailure"] == "reader_read_timeout"

    status = svc._analysis_stream_status(cam, 140.0)
    assert status["readerRunning"] is True
    assert status["status"] == "stalled"
    assert status["activeAnalysisStream"] is None


async def test_effective_noop_analysis_settings_do_not_restart_or_reset_camera(tmp_path, monkeypatch):
    cfg = Config(state_dir=tmp_path / "state")
    cfg.aiport.enabled = True
    cfg.resolve_defaults()
    svc = AiPortService(cfg, expected_fingerprint="0" * 64, detector=_DummyDetector())  # type: ignore[arg-type]
    cam = PairedCameraState(device_id="CAM_PROFILE", stream_url="rtsp://127.0.0.1/main")
    tracker = SimpleNamespace(reset_geometry=Mock())
    cam.tracker = tracker
    cam.latest_frame = b"preserve"
    cam.latest_frame_at = 20.0
    cam.analysis_frame_times.extend([19.0, 20.0])
    cam.analysis_generation = 9
    task = SimpleNamespace(done=lambda: False)
    cam.analyzer_task = task
    svc._cameras[cam.device_id] = cam
    ensure_analyzer = Mock()
    monkeypatch.setattr(svc, "_ensure_analyzer", ensure_analyzer)

    result = await svc.update_analysis_profile({
        "deviceId": cam.device_id,
        "profileToken": None,
        "detectFps": cfg.aiport.detect_fps,
        "maxWidth": cfg.aiport.analyze_max_width,
    })

    assert result["ok"] is True and result["unchanged"] is True
    assert cam.analysis_generation == 9
    assert cam.latest_frame == b"preserve" and cam.latest_frame_at == 20.0
    assert list(cam.analysis_frame_times) == [19.0, 20.0]
    assert cam.analyzer_task is task
    tracker.reset_geometry.assert_not_called()
    ensure_analyzer.assert_not_called()


async def test_omitted_profile_preserves_fixed_intent_and_explicit_null_clears(tmp_path, monkeypatch):
    cfg = Config(state_dir=tmp_path / "state")
    cfg.aiport.enabled = True
    cfg.resolve_defaults()
    svc = AiPortService(cfg, expected_fingerprint="0" * 64, detector=_DummyDetector())  # type: ignore[arg-type]
    cam = PairedCameraState(device_id="020000000001", stream_url="rtsp://127.0.0.1/main")
    cam.analysis_mode = "profile"
    cam.analysis_profile_token = "minor"
    cam.analysis_source_token = "source-a"
    cam.analysis_source_config_token = "config-a"
    cam.analysis_blocked = True  # Metadata edits work even while discovery is unavailable.
    svc._cameras[cam.device_id] = cam
    svc._analysis_profiles[cam.device_id] = {
        "profileToken": "minor", "sourceToken": "source-a", "sourceConfigToken": "config-a",
    }
    restart = Mock()
    monkeypatch.setattr(svc, "_ensure_analyzer", restart)
    await svc.update_analysis_profile({"deviceId": cam.device_id, "name": "Entry"})
    assert cam.analysis_profile_token == "minor" and cam.analysis_blocked
    assert svc._analysis_profiles[cam.device_id]["sourceConfigToken"] == "config-a"
    restart.assert_not_called()

    def activate(_cam):
        now = time.monotonic()
        cam.analysis_reader_process = SimpleNamespace(returncode=None, pid=123)
        cam.analysis_reader_analysis_generation = cam.analysis_generation
        cam.analysis_reader_input_id = svc._media_input_id(cam.stream_url)
        cam.analysis_consumer_last_completed_mono = now
        cam.analysis_ready_event.set()

    monkeypatch.setattr(svc, "_ensure_analyzer", activate)
    await svc.update_analysis_profile({"deviceId": cam.device_id, "profileToken": None})
    assert cam.analysis_mode == "follow_protect"
    assert "profileToken" not in svc._analysis_profiles[cam.device_id]


async def test_locking_same_paired_source_preserves_reader_and_intent(tmp_path, monkeypatch):
    cfg = Config(state_dir=tmp_path / "state")
    cfg.aiport.enabled = True
    cfg.resolve_defaults()
    svc = AiPortService(cfg, expected_fingerprint="0" * 64, detector=_DummyDetector())  # type: ignore[arg-type]
    paired, _ = _paired_and_minor_profiles()
    cam = PairedCameraState(device_id="020000000001", stream_url=paired.rtsp_url)
    cam.profile_catalog = [paired]
    cam.analysis_generation = cam.analysis_reader_analysis_generation = 7
    cam.analysis_reader_process = SimpleNamespace(returncode=None, pid=123)
    cam.analysis_reader_input_id = svc._media_input_id(cam.stream_url)
    cam.latest_frame_at = cam.analysis_consumer_last_completed_mono = time.monotonic()
    svc._cameras[cam.device_id] = cam
    restart = Mock()
    monkeypatch.setattr(svc, "_ensure_analyzer", restart)
    result = await svc.update_analysis_profile({"deviceId": cam.device_id, "profileToken": paired.profile.token})
    assert not result["readerRestarted"]
    assert cam.analysis_generation == 7
    assert cam.analysis_mode == "profile"
    assert svc._analysis_profiles[cam.device_id]["profileToken"] == paired.profile.token
    assert svc._analysis_profiles[cam.device_id]["sourceToken"] == paired.profile.source_token
    restart.assert_not_called()


async def test_camera_metadata_and_lpr_overrides_persist_without_reader_restart(tmp_path, monkeypatch):
    cfg = Config(state_dir=tmp_path / "state")
    cfg.aiport.enabled = True
    cfg.resolve_defaults()
    svc = AiPortService(cfg, expected_fingerprint="0" * 64, detector=_DummyDetector())  # type: ignore[arg-type]
    cam = PairedCameraState(device_id="CAM_PROFILE", stream_url="rtsp://127.0.0.1/main")
    cam.enabled_types = {"person"}
    tracker = SimpleNamespace(allowed_types={"person"}, reset_geometry=Mock())
    cam.tracker = tracker
    cam.latest_frame = b"preserve"
    cam.latest_frame_at = 20.0
    cam.analysis_frame_times.extend([19.0, 20.0])
    cam.analysis_generation = 9
    cam.analyzer_task = SimpleNamespace(done=lambda: False)
    svc._cameras[cam.device_id] = cam
    ensure_analyzer = Mock()
    monkeypatch.setattr(svc, "_ensure_analyzer", ensure_analyzer)

    result = await svc.update_analysis_profile({
        "deviceId": cam.device_id,
        "profileToken": None,
        "detectFps": cfg.aiport.detect_fps,
        "maxWidth": cfg.aiport.analyze_max_width,
        "packageEnabled": False,
        "lprProvider": "disabled",
        "name": "Driveway",
    })

    saved = json.loads(svc._analysis_profile_path.read_text(encoding="utf-8"))
    assert result["ok"] is True and result["readerRestarted"] is False
    assert cam.analysis_generation == 9
    assert cam.latest_frame == b"preserve" and cam.latest_frame_at == 20.0
    assert list(cam.analysis_frame_times) == [19.0, 20.0]
    assert tracker.allowed_types == {"person"}
    tracker.reset_geometry.assert_not_called()
    ensure_analyzer.assert_not_called()
    assert cam.friendly_name_override == "Driveway"
    assert saved["version"] == 2
    assert saved["cameras"][cam.device_id]["name"] == "Driveway"
    assert saved["cameras"][cam.device_id]["lprProvider"] == "disabled"
    assert saved["cameras"][cam.device_id]["packageEnabled"] is False


async def test_analysis_settings_v1_migrate_and_defaults_restart_only_inheriting_cameras(
    tmp_path, monkeypatch
):
    state_dir = tmp_path / "state"
    settings_path = state_dir / "aiport" / "analysis_profiles.json"
    settings_path.parent.mkdir(parents=True)
    settings_path.write_text(json.dumps({
        "version": 1,
        "cameras": {
            "AABBCCDDEEFF": {
                "profileToken": "minor",
                "sourceToken": "source-a",
                "sourceConfigToken": "source-config-a",
                "detectFps": 1.0,
                "maxWidth": 640,
            }
        },
    }))
    cfg = Config(state_dir=state_dir)
    cfg.aiport.enabled = True
    cfg.resolve_defaults()
    svc = AiPortService(cfg, expected_fingerprint="0" * 64, detector=_DummyDetector())  # type: ignore[arg-type]
    assert svc._analysis_profiles["AABBCCDDEEFF"]["profileToken"] == "minor"

    inheriting = PairedCameraState(device_id="CAM_DEFAULT", stream_url="rtsp://127.0.0.1/a")
    overridden = PairedCameraState(device_id="CAM_OVERRIDE", stream_url="rtsp://127.0.0.1/b")
    overridden.analysis_detect_fps = 2.0
    svc._cameras = {inheriting.device_id: inheriting, overridden.device_id: overridden}
    restarted: list[str] = []

    async def record_restart(cam):
        restarted.append(cam.device_id)
        return cam.device_id, True

    monkeypatch.setattr(svc, "_restart_analysis_reader_for_settings", record_restart)
    result = await svc.update_analysis_defaults({"detectFps": 3.0})

    persisted = json.loads(settings_path.read_text(encoding="utf-8"))
    assert persisted["version"] == 2
    assert persisted["cameras"]["AABBCCDDEEFF"]["sourceConfigToken"] == "source-config-a"
    assert persisted["defaults"]["detectFps"] == 3.0
    assert result["restartedCameras"] == ["CAM_DEFAULT"]
    assert restarted == ["CAM_DEFAULT"]


async def test_analysis_profile_is_not_enabled_when_media_security_check_fails(tmp_path, monkeypatch):
    cfg = Config(state_dir=tmp_path / "state")
    cfg.aiport.enabled = True
    cfg.resolve_defaults()
    svc = AiPortService(cfg, expected_fingerprint="0" * 64, detector=_DummyDetector())  # type: ignore[arg-type]
    stream_url = "rtsp://fixture-user:fixture-secret@127.0.0.1:554/main"
    cam = PairedCameraState(device_id="CAM_PROFILE", stream_url=stream_url)
    cam.profile_catalog = [
        OnvifProfileStream(
            OnvifProfile("profile-main", "H264", 1920, 1080, 25, 4096, "source-camera"),
            stream_url,
            matches_paired_stream=True,
            playback={"status": "playable", "decodedFrames": 1},
            view_compatible=True,
        ),
        OnvifProfileStream(
            OnvifProfile("profile-low", "H264", 1280, 720, 15, 1024, "source-camera"),
            "rtsp://fixture-user:fixture-secret@127.0.0.1:554/sub",
            playback={"status": "playable", "decodedFrames": 1},
            view_compatible=True,
        ),
    ]
    svc._cameras[cam.device_id] = cam

    def reject_unverified_media_tools(*_args, **_kwargs):
        raise ProfileMediaSecurityError("synthetic fixture failure")

    def unexpected_reader(*_args, **_kwargs):
        raise AssertionError("unverified independent reader was created")

    monkeypatch.setattr("keystone.aiport.verify_profile_media_tools", reject_unverified_media_tools)
    monkeypatch.setattr(svc, "_create_analysis_relay", unexpected_reader)

    try:
        await svc.update_analysis_profile(
            {"deviceId": cam.device_id, "profileToken": "profile-low"}
        )
    except ValueError as exc:
        assert "failed security verification" in str(exc)
    else:
        raise AssertionError("independent profile was enabled without verified media tools")

    assert cam.analysis_mode == "follow_protect"
    assert cam.analysis_profile_token is None
    assert cam.stream_url == stream_url
    assert cam.analysis_relay is None
    assert not svc._analysis_profile_path.exists()


async def test_unplayable_analysis_candidate_keeps_previous_source_and_does_not_persist(tmp_path, monkeypatch):
    cfg = Config(state_dir=tmp_path / "state")
    cfg.aiport.enabled = True
    cfg.resolve_defaults()
    svc = AiPortService(cfg, expected_fingerprint="0" * 64, detector=_DummyDetector())  # type: ignore[arg-type]
    stream_url = "rtsp://fixture-user:fixture-secret@127.0.0.1:554/main"
    cam = PairedCameraState(device_id="CAM_PROFILE", stream_url=stream_url)
    cam.profile_catalog = [
        OnvifProfileStream(
            OnvifProfile(
                "profile-main", "H264", 1920, 1080, 25, 4096, "source-camera",
                "Paired main", False, "source-config",
            ),
            stream_url,
            matches_paired_stream=True,
            observed={"codec": "h264", "width": 1920, "height": 1080, "fps": 25},
            playback={"status": "playable", "decodedFrames": 1},
            view_compatible=True,
        ),
        OnvifProfileStream(
            OnvifProfile("profile-low", "H264", 1280, 720, 15, 1024, "source-camera"),
            "rtsp://fixture-user:fixture-secret@127.0.0.1:554/sub",
            matches_paired_stream=False,
            playback={"status": "playable"},
            view_compatible=True,
        ),
    ]
    cam.profile_observed_paired = {"codec": "h264", "width": 1920, "height": 1080}
    svc._cameras[cam.device_id] = cam

    monkeypatch.setattr("keystone.aiport.verify_profile_media_tools", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(
        svc,
        "_create_analysis_relay",
        lambda *_args: (_ for _ in ()).throw(
            AssertionError("unplayable Direct RTSP candidate must not create a relay")
        ),
    )
    monkeypatch.setattr("keystone.aiport.resolve_ffprobe", lambda _path: "/usr/bin/ffprobe")
    monkeypatch.setattr(
        "keystone.aiport.verify_rtsp_profile_transport",
        AsyncMock(return_value={
            "status": "not_observed",
            "decodedFrames": 0,
            "observed": None,
        }),
    )

    try:
        await svc.update_analysis_profile(
            {"deviceId": cam.device_id, "profileToken": "profile-low"}
        )
    except ValueError as exc:
        assert "verified decoded video frame" in str(exc)
    else:
        raise AssertionError("unplayable candidate was accepted")

    assert cam.analysis_fallback_count == 1
    assert cam.analysis_mode == "follow_protect"
    assert cam.analysis_relay is None
    assert cam.stream_url == stream_url
    assert not svc._analysis_profile_path.exists()
    assert cam.analysis_fallback_count == 1


async def test_profile_candidate_can_use_declared_paired_geometry_when_shared_reader_is_unobserved(
    tmp_path, monkeypatch
):
    cfg = Config(state_dir=tmp_path / "state")
    cfg.aiport.enabled = True
    cfg.resolve_defaults()
    svc = AiPortService(cfg, expected_fingerprint="0" * 64, detector=_DummyDetector())  # type: ignore[arg-type]
    stream_url = "rtsp://fixture-user:fixture-secret@127.0.0.1:554/main"
    paired = OnvifProfile(
        "profile-main", "H264", 1920, 1080, 25, 4096, "source-camera",
        source_config_token="same-source-config",
    )
    candidate_profile = OnvifProfile(
        "profile-low", "H264", 704, 576, 1, 512, "source-camera",
        source_config_token="same-source-config",
    )
    cam = PairedCameraState(device_id="CAM_PROFILE", stream_url=stream_url)
    cam.profile_catalog = [
        OnvifProfileStream(
            paired,
            stream_url,
            matches_paired_stream=True,
            playback={"status": "playable", "decodedFrames": 1},
            view_compatible=True,
        ),
        OnvifProfileStream(
            candidate_profile,
            "rtsp://fixture-user:fixture-secret@127.0.0.1:554/sub",
            playback={"status": "playable", "decodedFrames": 1},
            view_compatible=True,
        ),
    ]
    # The Protect reader has not yielded metadata. The ONVIF paired profile is identified by
    # its URI, and the selected profile matches its source configuration and observed DAR.
    cam.profile_observed_paired = None
    svc._cameras[cam.device_id] = cam

    class CandidateRelay:
        rtsp_url = cam.profile_catalog[1].rtsp_url
        restarts = 0
        avc_incompatible = False
        running = True

        def start(self):
            return None

        async def stop(self):
            self.running = False

    candidate = CandidateRelay()
    monkeypatch.setattr("keystone.aiport.verify_profile_media_tools", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(svc, "_create_analysis_relay", lambda *_args: candidate)
    monkeypatch.setattr("keystone.aiport.resolve_ffprobe", lambda _path: "/usr/bin/ffprobe")
    monkeypatch.setattr(
        "keystone.aiport.verify_rtsp_profile_transport",
        AsyncMock(return_value={
            "status": "playable",
            "decodedFrames": 1,
            "observed": {
                "codec": "h264", "width": 704, "height": 576,
                "sampleAspectRatio": "32:22", "displayAspectRatio": "16:9",
            },
        }),
    )
    monkeypatch.setattr(
        "keystone.aiport.probe_paired_relay",
        AsyncMock(return_value={
            "codec": "h264",
            "width": 704,
            "height": 576,
            "sampleAspectRatio": "32:22",
            "displayAspectRatio": "16:9",
            "decodedFrames": 1,
        }),
    )

    def start_analyzer(_cam):
        now = time.monotonic()
        cam.analysis_status = "active"
        cam.latest_frame_at = now
        cam.analysis_reader_process = SimpleNamespace(returncode=None, pid=654)
        cam.analyzer_task = SimpleNamespace(done=lambda: False)
        cam.analysis_reader_generation += 1
        cam.analysis_reader_analysis_generation = cam.analysis_generation
        cam.analysis_reader_started_mono = now - 0.1
        cam.analysis_consumer_last_completed_mono = now
        cam.analysis_reader_input_id = svc._media_input_id(svc._analysis_stream_url(cam))
        cam.analysis_reader_input_observed = {
            "codec": "h264", "width": 704, "height": 576,
        }
        cam.analysis_ready_event.set()

    monkeypatch.setattr(svc, "_ensure_analyzer", start_analyzer)
    result = await svc.update_analysis_profile({
        "deviceId": cam.device_id,
        "profileToken": "profile-low",
    })

    assert result["ok"] is True
    assert result["readerRestarted"] is True
    assert result["active"] is True
    assert cam.profile_observed_paired is None
    assert cam.analysis_mode == "profile"
    assert cam.analysis_profile_token == "profile-low"
    assert cam.stream_url == stream_url


@pytest.mark.parametrize(
    ("reader_started", "expected_failure"),
    [
        (False, "analysis_reader_start_failed"),
        (True, "analysis_reader_exited_before_first_frame"),
    ],
)
async def test_candidate_that_fails_to_activate_restores_the_previous_analysis_source(
    tmp_path, monkeypatch, reader_started, expected_failure,
):
    cfg = Config(state_dir=tmp_path / "state")
    cfg.aiport.enabled = True
    cfg.resolve_defaults()
    svc = AiPortService(cfg, expected_fingerprint="0" * 64, detector=_DummyDetector())  # type: ignore[arg-type]
    stream_url = "rtsp://fixture-user:fixture-secret@127.0.0.1:554/main"
    cam = PairedCameraState(device_id="CAM_PROFILE", stream_url=stream_url)
    cam.profile_catalog = [
        OnvifProfileStream(
            OnvifProfile("profile-main", "H264", 1920, 1080, 25, 4096, "source-camera", source_config_token="source-config"),
            stream_url,
            matches_paired_stream=True,
            observed={"codec": "h264", "width": 1920, "height": 1080},
            playback={"status": "playable", "decodedFrames": 1},
            view_compatible=True,
        ),
        OnvifProfileStream(
            OnvifProfile(
                "profile-low",
                "H264",
                1280,
                720,
                15,
                1024,
                "source-camera",
                source_config_token="source-config",
            ),
            "rtsp://fixture-user:fixture-secret@127.0.0.1:554/sub",
            playback={"status": "playable", "decodedFrames": 1},
            view_compatible=True,
        ),
    ]
    cam.profile_observed_paired = {"codec": "h264", "width": 1920, "height": 1080}
    svc._cameras[cam.device_id] = cam

    monkeypatch.setattr("keystone.aiport.verify_profile_media_tools", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(
        svc,
        "_create_analysis_relay",
        lambda *_args: (_ for _ in ()).throw(AssertionError("independent direct RTSP must not create a relay")),
    )
    ensure_calls = 0

    def ensure_analyzer(_cam):
        nonlocal ensure_calls
        ensure_calls += 1
        if reader_started and ensure_calls == 1:
            # A Reader generation was created, then exited before emitting its first JPEG.
            cam.analysis_reader_generation += 1
            cam.analysis_reader_analysis_generation = cam.analysis_generation

    monkeypatch.setattr(svc, "_ensure_analyzer", ensure_analyzer)
    monkeypatch.setattr("keystone.aiport.ANALYSIS_SWITCH_READY_TIMEOUT_S", 0.01)
    monkeypatch.setattr("keystone.aiport.resolve_ffprobe", lambda _path: "/usr/bin/ffprobe")
    monkeypatch.setattr(
        "keystone.aiport.verify_rtsp_profile_transport",
        AsyncMock(return_value={
            "status": "playable",
            "decodedFrames": 1,
            "observed": {"codec": "h264", "width": 1280, "height": 720},
        }),
    )
    monkeypatch.setattr(
        "keystone.aiport.probe_paired_relay",
        AsyncMock(return_value={"codec": "h264", "width": 1280, "height": 720, "decodedFrames": 1}),
    )

    try:
        await svc.update_analysis_profile(
            {"deviceId": cam.device_id, "profileToken": "profile-low"}
        )
    except ValueError as exc:
        assert "previous analysis source was restored" in str(exc)
    else:
        raise AssertionError("reader activation failure did not reject the Profile")

    assert cam.analysis_mode == "follow_protect"
    assert cam.analysis_relay is None
    assert cam.analysis_failure == expected_failure
    assert cam.analysis_switch_failure == expected_failure
    assert cam.analysis_fallback_count == 1
    assert cam.analysis_generation == 2
    assert svc._analysis_profiles == {}
    assert not svc._analysis_profile_path.exists()


@pytest.mark.parametrize(
    ("declared_codec", "observed_codec"),
    [
        ("H264", "h264"),
        ("H265", "hevc"),
        ("H264", "hevc"),
        ("H265", "h264"),
    ],
)
async def test_profile_activation_uses_hardened_direct_rtsp_for_observed_codec(
    tmp_path, monkeypatch, declared_codec, observed_codec
):
    cfg = Config(state_dir=tmp_path / "state")
    cfg.aiport.enabled = True
    cfg.resolve_defaults()
    svc = AiPortService(cfg, expected_fingerprint="0" * 64, detector=_DummyDetector())  # type: ignore[arg-type]
    stream_url = "rtsp://fixture-user:fixture-secret@127.0.0.1:554/main"
    paired = OnvifProfile(
        "profile-main", "H264", 1920, 1080, 25, 4096, "source-camera",
        source_config_token="same-source-config",
    )
    minor = OnvifProfile(
        "profile-minor", declared_codec, 640, 360, 1, 512, "source-camera",
        source_config_token="same-source-config",
    )
    cam = PairedCameraState(device_id="CAM_PROFILE", stream_url=stream_url)
    cam.tracker = SmartDetectTracker(device_id=cam.device_id, snapshots=SnapshotRingBuffer())
    cam.tracker._line_open.add(9)
    cam.tracker._line_level[9] = 1
    cam.profile_catalog = [
        OnvifProfileStream(paired, stream_url, matches_paired_stream=True, playback={"status": "playable"}),
        OnvifProfileStream(
            minor, "rtsp://fixture-user:fixture-secret@127.0.0.1:554/minor",
            observed={"codec": "hevc", "width": 640, "height": 360, "fps": 0.8},
            playback={"status": "playable", "decodedFrames": 1},
            view_compatible=True,
        ),
    ]
    svc._cameras[cam.device_id] = cam

    monkeypatch.setattr("keystone.aiport.verify_profile_media_tools", lambda *_args, **_kwargs: {})
    monkeypatch.setattr("keystone.aiport.resolve_ffprobe", lambda _path: "/usr/bin/ffprobe")
    verify = AsyncMock(return_value={
        "status": "playable",
        "decodedFrames": 1,
        "observed": {
            "codec": observed_codec, "width": 640, "height": 360, "fps": 0.8,
            "sampleAspectRatio": "1:1", "displayAspectRatio": "16:9",
        },
    })
    monkeypatch.setattr("keystone.aiport.verify_rtsp_profile_transport", verify)

    def forbidden_candidate_relay(*_args, **_kwargs):
        raise AssertionError("independent Profile activation must not require an FLV relay")

    monkeypatch.setattr(svc, "_create_analysis_relay", forbidden_candidate_relay)
    probe_relay = AsyncMock(side_effect=AssertionError("independent Profile must use direct RTSP"))
    monkeypatch.setattr("keystone.aiport.probe_paired_relay", probe_relay)

    def start_analyzer(_cam):
        now = time.monotonic()
        cam.analysis_status = "active"
        cam.latest_frame_at = now
        cam.analysis_reader_process = SimpleNamespace(returncode=None, pid=654)
        cam.analyzer_task = SimpleNamespace(done=lambda: False)
        cam.analysis_reader_generation += 1
        cam.analysis_reader_analysis_generation = cam.analysis_generation
        cam.analysis_reader_started_mono = now - 0.1
        cam.analysis_consumer_last_completed_mono = now
        cam.analysis_reader_input_id = svc._media_input_id(svc._analysis_stream_url(cam))
        cam.analysis_reader_input_observed = dict(verify.return_value["observed"])
        cam.analysis_ready_event.set()

    monkeypatch.setattr(svc, "_ensure_analyzer", start_analyzer)
    result = await svc.update_analysis_profile({
        "deviceId": cam.device_id,
        "profileToken": "profile-minor",
    })

    assert result["active"] is True
    assert cam.analysis_generation == 1
    assert cam.analysis_mode == "profile"
    assert cam.analysis_profile_token == "profile-minor"
    assert not cam.tracker._line_open
    assert not cam.tracker._line_level
    assert cam.analysis_relay is None
    assert svc._local_analysis_flv_relay(cam) is None
    assert cam.stream_url == stream_url
    verify.assert_awaited_once()
    assert verify.await_args.kwargs == {"transport": "tcp", "timeout": 60.0}
    probe_relay.assert_not_awaited()


async def test_profile_activation_waits_for_old_analyzer_cleanup_before_starting_replacement(
    tmp_path, monkeypatch,
):
    cfg = Config(state_dir=tmp_path / "state")
    cfg.aiport.enabled = True
    cfg.resolve_defaults()
    svc = AiPortService(cfg, expected_fingerprint="0" * 64, detector=_DummyDetector())  # type: ignore[arg-type]
    stream_url = "rtsp://fixture-user:fixture-secret@127.0.0.1:554/main"
    paired = OnvifProfile(
        "profile-main", "H264", 2560, 1440, 25, 8192, "same-source",
        source_config_token="same-config",
    )
    minor = OnvifProfile(
        "profile-minor", "H264", 640, 360, 1, 512, "same-source",
        source_config_token="same-config",
    )
    cam = PairedCameraState(device_id="CAM_PROFILE", stream_url=stream_url)
    cam.profile_catalog = [
        OnvifProfileStream(paired, stream_url, matches_paired_stream=True),
        OnvifProfileStream(
            minor,
            "rtsp://fixture-user:fixture-secret@127.0.0.1:554/minor",
            observed={
                "codec": "hevc", "width": 640, "height": 360, "fps": 0.8,
                "sampleAspectRatio": "1:1", "displayAspectRatio": "16:9",
            },
            playback={"status": "playable", "decodedFrames": 13},
            view_compatible=True,
        ),
    ]
    cam.tracker = SmartDetectTracker(device_id=cam.device_id, snapshots=SnapshotRingBuffer())
    svc._cameras[cam.device_id] = cam
    cleanup_finished = asyncio.Event()

    async def old_analyzer():
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0.02)
            cam.snapshot_frames = "old-generation-cleanup"
            cam.analysis_ready_event.set()
            cleanup_finished.set()

    old_task = asyncio.create_task(old_analyzer())
    cam.analyzer_task = old_task
    # Let the task enter its body before profile activation cancels it. Cancelling a
    # never-started task does not execute its finally block, so that would not model
    # an Analyzer that owns live resources and is unwinding during a switch.
    await asyncio.sleep(0)
    monkeypatch.setattr("keystone.aiport.verify_profile_media_tools", lambda *_args, **_kwargs: {})
    monkeypatch.setattr("keystone.aiport.resolve_ffprobe", lambda _path: "/usr/bin/ffprobe")
    monkeypatch.setattr(
        "keystone.aiport.verify_rtsp_profile_transport",
        AsyncMock(return_value={
            "status": "playable",
            "decodedFrames": 13,
            "observed": {
                "codec": "hevc", "width": 640, "height": 360, "fps": 0.8,
                "sampleAspectRatio": "1:1", "displayAspectRatio": "16:9",
            },
        }),
    )
    starts = 0

    def start_replacement(_cam):
        nonlocal starts
        starts += 1
        assert cleanup_finished.is_set()
        assert old_task.done()
        assert not _cam.analysis_ready_event.is_set()
        _cam.snapshot_frames = "replacement-generation-state"
        now = time.monotonic()
        _cam.analysis_reader_generation += 1
        _cam.analysis_reader_analysis_generation = _cam.analysis_generation
        _cam.analysis_reader_started_mono = now - 0.1
        _cam.analysis_consumer_last_completed_mono = now
        _cam.analysis_reader_process = SimpleNamespace(returncode=None, pid=654)
        _cam.analysis_reader_input_id = svc._media_input_id(svc._analysis_stream_url(_cam))
        _cam.analysis_reader_input_observed = {"codec": "hevc", "width": 640, "height": 360}
        _cam.analysis_ready_event.set()

    monkeypatch.setattr(svc, "_ensure_analyzer", start_replacement)

    result = await svc.update_analysis_profile({
        "deviceId": cam.device_id,
        "profileToken": minor.token,
    })

    assert result["ok"] is True
    assert cam.analysis_mode == "profile"
    assert cam.analysis_generation == 1
    assert cam.analysis_reader_analysis_generation == cam.analysis_generation
    assert cam.snapshot_frames == "replacement-generation-state"
    assert starts == 1


async def test_profile_activation_exception_is_rolled_back_and_sanitized(tmp_path, monkeypatch):
    cfg = Config(state_dir=tmp_path / "state")
    cfg.aiport.enabled = True
    cfg.resolve_defaults()
    svc = AiPortService(cfg, expected_fingerprint="0" * 64, detector=_DummyDetector())  # type: ignore[arg-type]
    stream_url = "rtsp://fixture-user:fixture-secret@127.0.0.1:554/main"
    paired = OnvifProfile(
        "profile-main", "H264", 2560, 1440, 25, 8192, "same-source",
        source_config_token="same-config",
    )
    minor = OnvifProfile(
        "profile-minor", "H264", 640, 360, 1, 512, "same-source",
        source_config_token="same-config",
    )
    cam = PairedCameraState(device_id="CAM_PROFILE", stream_url=stream_url)
    cam.profile_catalog = [
        OnvifProfileStream(paired, stream_url, matches_paired_stream=True),
        OnvifProfileStream(
            minor,
            "rtsp://fixture-user:fixture-secret@127.0.0.1:554/minor",
            observed={
                "codec": "hevc", "width": 640, "height": 360, "fps": 0.8,
                "sampleAspectRatio": "1:1", "displayAspectRatio": "16:9",
            },
            playback={"status": "playable", "decodedFrames": 13},
            view_compatible=True,
        ),
    ]
    cam.tracker = SmartDetectTracker(device_id=cam.device_id, snapshots=SnapshotRingBuffer())
    svc._cameras[cam.device_id] = cam
    monkeypatch.setattr("keystone.aiport.verify_profile_media_tools", lambda *_args, **_kwargs: {})
    monkeypatch.setattr("keystone.aiport.resolve_ffprobe", lambda _path: "/usr/bin/ffprobe")
    monkeypatch.setattr(
        "keystone.aiport.verify_rtsp_profile_transport",
        AsyncMock(return_value={
            "status": "playable",
            "decodedFrames": 13,
            "observed": {
                "codec": "hevc", "width": 640, "height": 360, "fps": 0.8,
                "sampleAspectRatio": "1:1", "displayAspectRatio": "16:9",
            },
        }),
    )
    starts = 0

    def fail_once_then_restore(_cam):
        nonlocal starts
        starts += 1
        if starts == 1:
            raise RuntimeError("private rtsp://fixture-user:fixture-secret@127.0.0.1/minor")
        _cam.analysis_ready_event.set()

    monkeypatch.setattr(svc, "_ensure_analyzer", fail_once_then_restore)

    with pytest.raises(ValueError, match="previous analysis source was restored") as exc_info:
        await svc.update_analysis_profile({
            "deviceId": cam.device_id,
            "profileToken": minor.token,
        })

    assert "fixture-secret" not in str(exc_info.value)
    assert cam.analysis_mode == "follow_protect"
    assert cam.analysis_generation == 2
    assert cam.analysis_switch_failure == "candidate_activation_failed"
    assert starts == 2
    assert svc._analysis_profiles == {}
    assert not svc._analysis_profile_path.exists()


async def test_failed_candidate_validation_preserves_old_consumer_generation(tmp_path, monkeypatch):
    cfg = Config(state_dir=tmp_path / "state")
    cfg.aiport.enabled = True
    cfg.resolve_defaults()
    svc = AiPortService(cfg, expected_fingerprint="0" * 64, detector=_DummyDetector())  # type: ignore[arg-type]
    stream_url = "rtsp://fixture-user:fixture-secret@127.0.0.1:554/main"
    cam = PairedCameraState(device_id="CAM_PROFILE", stream_url=stream_url)
    cam.analysis_generation = 8
    cam.profile_catalog = [
        OnvifProfileStream(
            OnvifProfile("paired", "H264", 1920, 1080, 25, 4096, "source-camera"),
            stream_url, matches_paired_stream=True, playback={"status": "playable"},
        ),
        OnvifProfileStream(
            OnvifProfile("minor", "H264", 640, 360, 1, 512, "source-camera"),
            "rtsp://fixture-user:fixture-secret@127.0.0.1:554/minor",
            playback={"status": "playable", "decodedFrames": 1}, view_compatible=True,
        ),
    ]
    old_consumer = asyncio.create_task(asyncio.sleep(60))
    cam.analyzer_task = old_consumer
    svc._cameras[cam.device_id] = cam
    monkeypatch.setattr("keystone.aiport.verify_profile_media_tools", lambda *_args, **_kwargs: {})
    monkeypatch.setattr("keystone.aiport.resolve_ffprobe", lambda _path: "/usr/bin/ffprobe")
    monkeypatch.setattr(
        "keystone.aiport.verify_rtsp_profile_transport",
        AsyncMock(return_value={"status": "not_observed", "decodedFrames": 0, "observed": None}),
    )

    try:
        try:
            await svc.update_analysis_profile({"deviceId": cam.device_id, "profileToken": "minor"})
        except ValueError as exc:
            assert "verified decoded video frame" in str(exc)
        else:
            raise AssertionError("unverified candidate was enabled")
        assert cam.analysis_generation == 8
        assert cam.analyzer_task is old_consumer and not old_consumer.cancelled()
        assert cam.analysis_mode == "follow_protect"
        assert cam.analysis_switch_failure == "candidate_rtsp_verification_failed"
        assert not svc._analysis_profile_path.exists()
    finally:
        old_consumer.cancel()
        await asyncio.gather(old_consumer, return_exceptions=True)


async def test_candidate_persistence_failure_rolls_back_after_consumer_validation(tmp_path, monkeypatch):
    cfg = Config(state_dir=tmp_path / "state")
    cfg.aiport.enabled = True
    cfg.resolve_defaults()
    svc = AiPortService(cfg, expected_fingerprint="0" * 64, detector=_DummyDetector())  # type: ignore[arg-type]
    stream_url = "rtsp://fixture-user:fixture-secret@127.0.0.1:554/main"
    cam = PairedCameraState(device_id="CAM_PROFILE", stream_url=stream_url)
    cam.analysis_generation = 11
    cam.profile_catalog = [
        OnvifProfileStream(
            OnvifProfile("paired", "H264", 1920, 1080, 25, 4096, "source-a", source_config_token="cfg-a"),
            stream_url, matches_paired_stream=True, playback={"status": "playable"},
        ),
        OnvifProfileStream(
            OnvifProfile("minor", "H264", 640, 360, 1, 512, "source-a", source_config_token="cfg-a"),
            "rtsp://fixture-user:fixture-secret@127.0.0.1:554/minor",
            playback={"status": "playable", "decodedFrames": 1}, view_compatible=True,
        ),
    ]
    old_consumer = asyncio.create_task(asyncio.sleep(60))
    cam.analyzer_task = old_consumer
    svc._cameras[cam.device_id] = cam
    monkeypatch.setattr("keystone.aiport.verify_profile_media_tools", lambda *_args, **_kwargs: {})
    monkeypatch.setattr("keystone.aiport.resolve_ffprobe", lambda _path: "/usr/bin/ffprobe")
    monkeypatch.setattr(
        "keystone.aiport.verify_rtsp_profile_transport",
        AsyncMock(return_value={
            "status": "playable", "decodedFrames": 1,
            "observed": {"codec": "hevc", "width": 640, "height": 360, "displayAspectRatio": "16:9"},
        }),
    )

    def fail_persist(_settings):
        raise OSError("synthetic persistence failure")

    def activate(_cam):
        now = time.monotonic()
        _cam.analysis_reader_process = SimpleNamespace(returncode=None, pid=123)
        _cam.analysis_reader_generation += 1
        _cam.analysis_reader_analysis_generation = _cam.analysis_generation
        _cam.analysis_reader_input_id = svc._media_input_id(svc._analysis_stream_url(_cam))
        _cam.analysis_reader_input_observed = {"codec": "hevc", "width": 640, "height": 360}
        _cam.analysis_consumer_last_completed_mono = now
        _cam.analysis_ready_event.set()

    monkeypatch.setattr(svc, "_ensure_analyzer", activate)
    monkeypatch.setattr(svc, "_write_analysis_profiles", fail_persist)
    try:
        try:
            await svc.update_analysis_profile({"deviceId": cam.device_id, "profileToken": "minor"})
        except ValueError as exc:
            assert "previous analysis restored" in str(exc)
        else:
            raise AssertionError("Profile activated when the settings write failed")
        assert cam.analysis_generation == 13
        assert old_consumer.cancelled()
        assert cam.analysis_mode == "follow_protect"
        assert cam.analysis_profile_token is None
    finally:
        old_consumer.cancel()
        await asyncio.gather(old_consumer, return_exceptions=True)


async def test_pairing_stop_during_persist_restores_old_saved_entry(tmp_path, monkeypatch):
    cfg = Config(state_dir=tmp_path / "state")
    cfg.aiport.enabled = True
    cfg.resolve_defaults()
    svc = AiPortService(cfg, expected_fingerprint="0" * 64, detector=_DummyDetector())  # type: ignore[arg-type]
    device_id = "CAM_PROFILE"
    stream_url = "rtsp://fixture-user:fixture-secret@127.0.0.1:554/main"
    cam = PairedCameraState(device_id=device_id, stream_url=stream_url)
    cam.profile_catalog = [
        OnvifProfileStream(
            OnvifProfile("paired", "H264", 1920, 1080, 25, 4096, "source-a", source_config_token="cfg-a"),
            stream_url, matches_paired_stream=True, playback={"status": "playable"},
        ),
        OnvifProfileStream(
            OnvifProfile("minor", "H264", 640, 360, 1, 512, "source-a", source_config_token="cfg-a"),
            "rtsp://fixture-user:fixture-secret@127.0.0.1:554/minor",
            playback={"status": "playable", "decodedFrames": 1}, view_compatible=True,
        ),
    ]
    svc._cameras[device_id] = cam
    svc._analysis_profiles[device_id] = {"packageEnabled": False}
    monkeypatch.setattr("keystone.aiport.verify_profile_media_tools", lambda *_args, **_kwargs: {})
    monkeypatch.setattr("keystone.aiport.resolve_ffprobe", lambda _path: "/usr/bin/ffprobe")
    monkeypatch.setattr(
        "keystone.aiport.verify_rtsp_profile_transport",
        AsyncMock(return_value={
            "status": "playable", "decodedFrames": 1,
            "observed": {"codec": "hevc", "width": 640, "height": 360, "displayAspectRatio": "16:9"},
        }),
    )
    write_profiles = svc._write_analysis_profiles

    def stop_pairing_after_save(settings, defaults=None):
        write_profiles(settings, defaults)
        cam.stopping_pipelines = True

    monkeypatch.setattr(svc, "_write_analysis_profiles", stop_pairing_after_save)

    def activate(_cam):
        now = time.monotonic()
        _cam.analysis_reader_process = SimpleNamespace(returncode=None, pid=123)
        _cam.analysis_reader_generation += 1
        _cam.analysis_reader_analysis_generation = _cam.analysis_generation
        _cam.analysis_reader_input_id = svc._media_input_id(svc._analysis_stream_url(_cam))
        _cam.analysis_reader_input_observed = {"codec": "hevc", "width": 640, "height": 360}
        _cam.analysis_consumer_last_completed_mono = now
        _cam.analysis_ready_event.set()

    monkeypatch.setattr(svc, "_ensure_analyzer", activate)
    try:
        try:
            await svc.update_analysis_profile({"deviceId": device_id, "profileToken": "minor"})
        except ValueError as exc:
            assert "Candidate could not be committed" in str(exc)
        else:
            raise AssertionError("stale pairing was allowed to commit")
        saved = json.loads(svc._analysis_profile_path.read_text(encoding="utf-8"))
        assert saved["cameras"][device_id] == {"packageEnabled": False}
        assert cam.analysis_generation > 0
    finally:
        cam.stopping_pipelines = False


async def test_saved_hevc_profile_is_reverified_and_restored_to_direct_reader(tmp_path, monkeypatch):
    cfg = Config(state_dir=tmp_path / "state")
    cfg.aiport.enabled = True
    cfg.resolve_defaults()
    svc = AiPortService(cfg, expected_fingerprint="0" * 64, detector=_DummyDetector())  # type: ignore[arg-type]
    device_id = "CAM_PROFILE"
    stream_url = "rtsp://fixture-user:fixture-secret@127.0.0.1:554/main"
    paired = OnvifProfile("paired", "H264", 1920, 1080, 25, 4096, "source-a", source_config_token="cfg-a")
    minor = OnvifProfile("minor", "H264", 640, 360, 1, 512, "source-a", source_config_token="cfg-a")
    cam = PairedCameraState(device_id=device_id, stream_url=stream_url)
    cam.profile_catalog = [
        OnvifProfileStream(paired, stream_url, matches_paired_stream=True, playback={"status": "playable"}),
        OnvifProfileStream(
            minor, "rtsp://fixture-user:fixture-secret@127.0.0.1:554/minor",
            playback={"status": "playable", "decodedFrames": 1}, view_compatible=True,
        ),
    ]
    svc._cameras[device_id] = cam
    svc._analysis_profiles[device_id] = {
        "profileToken": "minor", "sourceToken": "source-a", "sourceConfigToken": "cfg-a",
    }
    monkeypatch.setattr(svc, "refresh_onvif_profiles", AsyncMock(return_value=True))
    monkeypatch.setattr("keystone.aiport.verify_profile_media_tools", lambda *_args, **_kwargs: {})
    monkeypatch.setattr("keystone.aiport.resolve_ffprobe", lambda _path: "/usr/bin/ffprobe")
    verify = AsyncMock(return_value={
        "status": "playable", "decodedFrames": 1,
        "observed": {"codec": "hevc", "width": 640, "height": 360, "displayAspectRatio": "16:9"},
    })
    monkeypatch.setattr("keystone.aiport.verify_rtsp_profile_transport", verify)

    def activate(_cam):
        now = time.monotonic()
        cam.analysis_status = "active"
        cam.latest_frame_at = now
        cam.analysis_reader_process = SimpleNamespace(returncode=None, pid=123)
        cam.analyzer_task = SimpleNamespace(done=lambda: False)
        cam.analysis_reader_generation += 1
        cam.analysis_reader_analysis_generation = cam.analysis_generation
        cam.analysis_reader_started_mono = now - 0.1
        cam.analysis_consumer_last_completed_mono = now
        cam.analysis_reader_input_id = svc._media_input_id(svc._analysis_stream_url(cam))
        cam.analysis_reader_input_observed = dict(verify.return_value["observed"])
        cam.analysis_ready_event.set()

    monkeypatch.setattr(svc, "_ensure_analyzer", activate)

    def forbidden_relay(*_args, **_kwargs):
        raise AssertionError("restored observed-HEVC Profile must use direct RTSP")

    monkeypatch.setattr(svc, "_create_analysis_relay", forbidden_relay)
    await svc._restore_saved_analysis_profile(cam)

    assert cam.analysis_mode == "profile"
    assert cam.analysis_profile_token == "minor"
    assert cam.analysis_relay is None
    assert cam.analysis_blocked is False
    verify.assert_awaited_once()


async def test_first_discovery_does_not_invalidate_saved_profile_during_restore(tmp_path, monkeypatch):
    cfg = Config(state_dir=tmp_path / "state")
    cfg.aiport.enabled = True
    cfg.resolve_defaults()
    svc = AiPortService(cfg, expected_fingerprint="0" * 64, detector=_DummyDetector())  # type: ignore[arg-type]
    paired, minor = _paired_and_minor_profiles()
    cam = PairedCameraState(device_id="020000000001", stream_url=paired.rtsp_url)
    cam.relay = SimpleNamespace(running=True, unavailable=False, avc_incompatible=False)
    svc._cameras[cam.device_id] = cam
    svc._analysis_profiles[cam.device_id] = {
        "profileToken": "minor", "sourceToken": "source-a", "sourceConfigToken": "source-config-a",
    }
    svc._prepare_saved_analysis_profile(cam)
    monkeypatch.setattr("keystone.aiport.discover_onvif_profiles", AsyncMock(return_value=[paired, minor]))
    monkeypatch.setattr("keystone.aiport.resolve_ffprobe", lambda _path: "/usr/bin/ffprobe")
    monkeypatch.setattr("keystone.aiport.probe_paired_relay", AsyncMock(return_value=paired.observed))
    monkeypatch.setattr("keystone.aiport.verify_profile_media_tools", lambda *_args, **_kwargs: {})
    monkeypatch.setattr("keystone.aiport.verify_rtsp_profile_transport", AsyncMock(return_value={
        "status": "playable", "probeComplete": True, "decodedFrames": 2, "observed": minor.observed,
    }))

    # The startup supervisor may win the race against the saved-profile restore task.
    assert await svc.refresh_onvif_profiles(cam.device_id, if_missing=True, trigger="startup")
    assert cam.analysis_blocked is True
    assert cam.analysis_status == "revalidating"
    assert cam.analysis_generation == 0
    assert cam.analysis_failure is None

    def activate(_cam):
        now = time.monotonic()
        cam.analysis_status = "active"
        cam.latest_frame_at = now
        cam.analysis_reader_process = SimpleNamespace(returncode=None, pid=123)
        cam.analyzer_task = SimpleNamespace(done=lambda: False)
        cam.analysis_reader_generation += 1
        cam.analysis_reader_analysis_generation = cam.analysis_generation
        cam.analysis_reader_started_mono = now - 0.1
        cam.analysis_consumer_last_completed_mono = now
        cam.analysis_reader_input_id = svc._media_input_id(svc._analysis_stream_url(cam))
        cam.analysis_reader_input_observed = dict(minor.observed)
        cam.analysis_ready_event.set()

    monkeypatch.setattr(svc, "_ensure_analyzer", activate)
    await svc._restore_saved_analysis_profile(cam)
    assert not cam.analysis_blocked
    assert cam.analysis_profile_token == "minor"
    assert cam.analysis_generation == cam.analysis_reader_analysis_generation == 1
    assert cam.analysis_consumer_last_completed_mono > 0


async def test_changed_active_profile_locator_still_blocks_reader(tmp_path, monkeypatch):
    cfg = Config(state_dir=tmp_path / "state")
    cfg.aiport.enabled = True
    cfg.resolve_defaults()
    svc = AiPortService(cfg, expected_fingerprint="0" * 64, detector=_DummyDetector())  # type: ignore[arg-type]
    paired, minor = _paired_and_minor_profiles()
    cam = PairedCameraState(device_id="020000000001", stream_url=paired.rtsp_url)
    cam.profile_catalog = [paired, minor]
    cam.profile_observed_paired = paired.observed
    cam.analysis_mode = "profile"
    cam.analysis_profile_token = "minor"
    cam.analysis_source_token = "source-a"
    cam.analysis_source_config_token = "source-config-a"
    cam.analysis_status = "active"
    cam.analysis_generation = 7
    cam.relay = SimpleNamespace(running=True, unavailable=False, avc_incompatible=False)
    reader = asyncio.create_task(asyncio.sleep(60))
    cam.analyzer_task = reader
    svc._cameras[cam.device_id] = cam
    changed = replace(minor, rtsp_url=minor.rtsp_url + "-changed")
    monkeypatch.setattr("keystone.aiport.discover_onvif_profiles", AsyncMock(return_value=[paired, changed]))
    monkeypatch.setattr("keystone.aiport.resolve_ffprobe", lambda _path: "/usr/bin/ffprobe")
    monkeypatch.setattr("keystone.aiport.probe_paired_relay", AsyncMock(return_value=paired.observed))
    monkeypatch.setattr("keystone.aiport.verify_rtsp_profile_transport", AsyncMock(return_value={
        "status": "playable", "probeComplete": True, "decodedFrames": 2, "observed": minor.observed,
    }))
    try:
        assert await svc.refresh_onvif_profiles(cam.device_id)
        assert cam.analysis_blocked
        assert cam.analysis_status == "failed"
        assert cam.analysis_failure == "selected_profile_changed_requires_review"
        assert cam.analysis_generation == 8
        assert reader.cancelled()
    finally:
        reader.cancel()
        await asyncio.gather(reader, return_exceptions=True)


def test_url_helpers_enforce_tls_ports_params_and_credential_boundaries():
    # Implicit https:// defaults to 443, not fallback port 80; malformed port returns None.
    assert _normalize_endpoint_url("https://198.51.100.9/onvif/media", "192.0.2.10", 80) == (
        "https://192.0.2.10:443/onvif/media"
    )
    assert _normalize_endpoint_url("http://198.51.100.9:badport/onvif/media", "192.0.2.10", 80) is None
    assert _normalize_endpoint_url(
        "http://198.51.100.9/onvif/media", "192.0.2.10", 443, require_https=True
    ) is None

    # rtsps:// must never downgrade to plaintext rtsp://.
    main_rtsps = urllib.parse.urlparse("rtsps://admin:pw@192.0.2.10:7441/main")
    assert _build_rtsp_url("rtsp://192.0.2.10:554/sub", main_rtsps) is None
    assert _build_rtsp_url("rtsps://192.0.2.10:7441/sub", main_rtsps) == (
        "rtsps://admin:pw@192.0.2.10:7441/sub"
    )

    # The returned URI is bound to the exact paired RTSP endpoint and port.
    main_rtsp = urllib.parse.urlparse("rtsp://admin:pw@192.0.2.10:554/main")
    assert _build_rtsp_url("rtsp://192.0.2.10:8554/sub", main_rtsp) is None
    assert _build_rtsp_url("rtsp://untrusted.invalid:554/sub", main_rtsp) == (
        "rtsp://admin:pw@192.0.2.10:554/sub"
    )
    assert _build_rtsp_url("rtsp://192.0.2.10:bad/sub", main_rtsp) is None

    # _same_stream_target distinguishes URL params and effective ports.
    assert not _same_stream_target("rtsp://192.0.2.10/cam;mode=main", "rtsp://192.0.2.10/cam;mode=sub")
    assert not _same_stream_target("rtsp://192.0.2.10:554/cam", "rtsp://192.0.2.10:8554/cam")
    assert _same_stream_target("rtsp://192.0.2.10/cam", "rtsp://192.0.2.10:554/cam")


async def test_discover_onvif_substream_http_digest_nc_and_xaddr_rewrite():
    realm = "cam-realm"
    nonce = "deadbeef1234"
    expected_user = "camuser"
    expected_pass = "s3cr3t!"
    seen_ncs: list[str] = []

    def _check_digest(auth: str, uri: str) -> bool:
        if not auth.startswith("Digest "):
            return False
        ha1 = hashlib.md5(f"{expected_user}:{realm}:{expected_pass}".encode()).hexdigest()
        ha2 = hashlib.md5(f"POST:{uri}".encode()).hexdigest()
        m_nc = re.search(r"nc=([0-9a-f]+)", auth)
        m_cnonce = re.search(r'cnonce="([^"]+)"', auth)
        m_resp = re.search(r'response="([^"]+)"', auth)
        if not m_nc or not m_cnonce or not m_resp:
            return False
        expected = hashlib.md5(
            f"{ha1}:{nonce}:{m_nc.group(1)}:{m_cnonce.group(1)}:auth:{ha2}".encode()
        ).hexdigest()
        if m_resp.group(1) != expected:
            return False
        seen_ncs.append(m_nc.group(1))
        return True

    async def handle_device(request: web.Request) -> web.Response:
        body = await request.text()
        if "GetServices" in body:
            return web.Response(status=400, text="not supported")
        xml = (
            '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope">'
            "<s:Body><GetCapabilitiesResponse><Capabilities>"
            f"<Media><XAddr>http://198.51.100.99:{request.url.port}/onvif/media</XAddr></Media>"
            "</Capabilities></GetCapabilitiesResponse></s:Body></s:Envelope>"
        )
        return web.Response(text=xml, content_type="application/soap+xml")

    async def handle_media(request: web.Request) -> web.Response:
        auth = request.headers.get("Authorization", "")
        if not _check_digest(auth, request.path):
            # Return both Basic and Digest challenges to verify Digest is preferred.
            resp = web.Response(status=401)
            resp.headers.add("WWW-Authenticate", f'Basic realm="{realm}"')
            resp.headers.add("WWW-Authenticate", f'Digest realm="{realm}", nonce="{nonce}", qop="auth"')
            return resp
        body = await request.text()
        if "GetProfiles" in body:
            xml = (
                '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope">'
                "<s:Body><GetProfilesResponse>"
                '<Profiles token="media_profile1"><VideoSourceConfiguration><SourceToken>src0</SourceToken></VideoSourceConfiguration>'
                "<VideoEncoderConfiguration><Encoding>H264</Encoding><Resolution><Width>3840</Width><Height>2160</Height></Resolution>"
                "<RateControl><FrameRateLimit>15</FrameRateLimit><BitrateLimit>8192</BitrateLimit></RateControl>"
                "</VideoEncoderConfiguration></Profiles>"
                '<Profiles token="media_profile2"><VideoSourceConfiguration><SourceToken>src0</SourceToken></VideoSourceConfiguration>'
                "<VideoEncoderConfiguration><Encoding>H264</Encoding><Resolution><Width>1280</Width><Height>720</Height></Resolution>"
                "<RateControl><FrameRateLimit>10</FrameRateLimit><BitrateLimit>1024</BitrateLimit></RateControl>"
                "</VideoEncoderConfiguration></Profiles>"
                "</GetProfilesResponse></s:Body></s:Envelope>"
            )
            return web.Response(text=xml, content_type="application/soap+xml")
        if "media_profile2" in body:
            xml = (
                '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope">'
                "<s:Body><GetStreamUriResponse><MediaUri>"
                "<Uri>rtsp://198.51.100.99/media/video2</Uri>"
                "</MediaUri></GetStreamUriResponse></s:Body></s:Envelope>"
            )
            return web.Response(text=xml, content_type="application/soap+xml")
        return web.Response(status=400)

    app = web.Application()
    app.router.add_post("/onvif/device_service", handle_device)
    app.router.add_post("/onvif/media", handle_media)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]

    try:
        sub = await discover_onvif_substream(
            f"rtsp://{expected_user}:s3cr3t%21@127.0.0.1:554/media/video1",
            main_width=3840,
            ports=(port,),
        )
        assert sub is not None
        assert sub.profile_token == "media_profile2"
        assert (sub.width, sub.height, sub.fps, sub.bitrate_kbps) == (1280, 720, 10, 1024)
        assert sub.url == f"rtsp://{expected_user}:s3cr3t%21@127.0.0.1:554/media/video2"
        # Reused nonce must increment nc monotonically.
        assert seen_ncs == ["00000001", "00000002"]
    finally:
        await runner.cleanup()


async def test_discover_onvif_substream_wsse_fallback_and_no_basic_leak():
    seen_wsse: list[bool] = []
    seen_basic = False

    async def handle_device(request: web.Request) -> web.Response:
        body = await request.text()
        if "GetSystemDateAndTime" in body:
            xml = (
                '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope">'
                "<s:Body><GetSystemDateAndTimeResponse><SystemDateAndTime><UTCDateTime>"
                "<Time><Hour>12</Hour><Minute>30</Minute><Second>0</Second></Time>"
                "<Date><Year>2026</Year><Month>6</Month><Day>15</Day></Date>"
                "</UTCDateTime></SystemDateAndTime></GetSystemDateAndTimeResponse></s:Body></s:Envelope>"
            )
            return web.Response(text=xml, content_type="application/soap+xml")
        xml = (
            '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope">'
            "<s:Body><GetCapabilitiesResponse><Capabilities>"
            f"<Media><XAddr>http://127.0.0.1:{request.url.port}/onvif/media</XAddr></Media>"
            "</Capabilities></GetCapabilitiesResponse></s:Body></s:Envelope>"
        )
        return web.Response(text=xml, content_type="application/soap+xml")

    async def handle_media(request: web.Request) -> web.Response:
        nonlocal seen_basic
        if request.headers.get("Authorization", "").lower().startswith("basic "):
            seen_basic = True
        body = await request.text()
        has_wsse = "PasswordDigest" in body and "2026-06-15T12:30:00Z" in body
        seen_wsse.append(has_wsse)
        if not has_wsse:
            # Offer Basic-only 401 -> must NOT send plaintext Basic auth; must fall back to WSSE.
            return web.Response(status=401, headers={"WWW-Authenticate": 'Basic realm="cam"'})
        if "GetProfiles" in body:
            xml = (
                '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope">'
                "<s:Body><GetProfilesResponse>"
                '<Profiles token="main"><VideoEncoderConfiguration>'
                "<Encoding>H264</Encoding><Resolution><Width>2560</Width><Height>1440</Height></Resolution>"
                "</VideoEncoderConfiguration></Profiles>"
                '<Profiles token="sub"><VideoEncoderConfiguration>'
                "<Encoding>H264</Encoding><Resolution><Width>640</Width><Height>360</Height></Resolution>"
                "<RateControl><FrameRateLimit>15</FrameRateLimit><BitrateLimit>512</BitrateLimit></RateControl>"
                "</VideoEncoderConfiguration></Profiles>"
                "</GetProfilesResponse></s:Body></s:Envelope>"
            )
            return web.Response(text=xml, content_type="application/soap+xml")
        xml = (
            '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope">'
            "<s:Body><GetStreamUriResponse><MediaUri>"
            "<Uri>rtsp://127.0.0.1/h264Preview_01_sub</Uri>"
            "</MediaUri></GetStreamUriResponse></s:Body></s:Envelope>"
        )
        return web.Response(text=xml, content_type="application/soap+xml")

    app = web.Application()
    app.router.add_post("/onvif/device_service", handle_device)
    app.router.add_post("/onvif/media", handle_media)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]

    try:
        sub = await discover_onvif_substream(
            "rtsp://admin:pass@127.0.0.1/h264Preview_01_main",
            main_width=2560,
            ports=(port,),
        )
        assert sub is not None
        assert not seen_basic
        assert sub.url == "rtsp://admin:pass@127.0.0.1/h264Preview_01_sub"
        assert (sub.width, sub.height) == (640, 360)
        assert seen_wsse == [False, True, True]
    finally:
        await runner.cleanup()


async def test_discover_onvif_substream_media2_and_port_fallback():
    """Non-ONVIF HTML/404/redirect on first port continues to second port; Media2 GetServices works."""
    redirect_followed = False

    async def handle_non_onvif(request: web.Request) -> web.Response:
        return web.Response(status=307, headers={"Location": f"http://127.0.0.1:{request.url.port}/trap"})

    async def handle_trap(request: web.Request) -> web.Response:
        nonlocal redirect_followed
        redirect_followed = True
        return web.Response(status=200, text="trapped")

    async def handle_device_m2(request: web.Request) -> web.Response:
        body = await request.text()
        if "GetServices" in body:
            xml = (
                '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope">'
                "<s:Body><GetServicesResponse><Service>"
                "<Namespace>http://www.onvif.org/ver20/media/wsdl</Namespace>"
                f"<XAddr>http://127.0.0.1:{request.url.port}/onvif/media2_service</XAddr>"
                "</Service></GetServicesResponse></s:Body></s:Envelope>"
            )
            return web.Response(text=xml, content_type="application/soap+xml")
        return web.Response(status=404)

    async def handle_media2(request: web.Request) -> web.Response:
        body = await request.text()
        if "GetProfiles" in body:
            # Per ONVIF Media2 §5.1.2, require Type elements before returning configs.
            assert "<Type>VideoSource</Type>" in body and "<Type>VideoEncoder</Type>" in body
            xml = (
                '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope">'
                "<s:Body><GetProfilesResponse>"
                '<Profiles token="m2_main"><Configurations>'
                '<VideoSource token="vs1"><SourceToken>src1</SourceToken></VideoSource>'
                '<VideoEncoder><Encoding>H264</Encoding><Resolution><Width>3840</Width><Height>2160</Height></Resolution>'
                "<RateControl><FrameRateLimit>20</FrameRateLimit><BitrateLimit>6000</BitrateLimit></RateControl></VideoEncoder>"
                "</Configurations></Profiles>"
                '<Profiles token="m2_sub"><Configurations>'
                '<VideoSource token="vs1"><SourceToken>src1</SourceToken></VideoSource>'
                '<VideoEncoder><Encoding>H264</Encoding><Resolution><Width>1280</Width><Height>720</Height></Resolution>'
                "<RateControl><FrameRateLimit>12</FrameRateLimit><BitrateLimit>1000</BitrateLimit></RateControl></VideoEncoder>"
                "</Configurations></Profiles>"
                "</GetProfilesResponse></s:Body></s:Envelope>"
            )
            return web.Response(text=xml, content_type="application/soap+xml")
        if "GetStreamUri" in body and "<Protocol>RTSP</Protocol>" in body and "m2_sub" in body:
            xml = (
                '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope">'
                "<s:Body><GetStreamUriResponse>"
                "<Uri>rtsp://127.0.0.1/stream_sub</Uri>"
                "</GetStreamUriResponse></s:Body></s:Envelope>"
            )
            return web.Response(text=xml, content_type="application/soap+xml")
        return web.Response(status=400)

    app1 = web.Application()
    app1.router.add_post("/onvif/device_service", handle_non_onvif)
    app1.router.add_post("/trap", handle_trap)
    r1 = web.AppRunner(app1)
    await r1.setup()
    s1 = web.TCPSite(r1, "127.0.0.1", 0)
    await s1.start()
    port1 = s1._server.sockets[0].getsockname()[1]

    app2 = web.Application()
    app2.router.add_post("/onvif/device_service", handle_device_m2)
    app2.router.add_post("/onvif/media2_service", handle_media2)
    r2 = web.AppRunner(app2)
    await r2.setup()
    s2 = web.TCPSite(r2, "127.0.0.1", 0)
    await s2.start()
    port2 = s2._server.sockets[0].getsockname()[1]

    try:
        sub = await discover_onvif_substream(
            "rtsp://admin:pw@127.0.0.1/stream_main",
            main_width=3840,
            ports=(port1, port2),
        )
        assert not redirect_followed
        assert sub is not None
        assert sub.profile_token == "m2_sub"
        assert sub.url == "rtsp://admin:pw@127.0.0.1/stream_sub"
        assert (sub.width, sub.height, sub.fps) == (1280, 720, 12)
    finally:
        await r1.cleanup()
        await r2.cleanup()


async def test_discover_onvif_substream_multisource_matches_only_paired_camera():
    """Multi-channel ONVIF NVR/dual-lens camera must match source token and refuse ambiguous matches."""
    uris = {
        "camA_main": "rtsp://127.0.0.1/ch1/main",
        "camA_sub": "rtsp://127.0.0.1/ch1/sub",
        "camB_main": "rtsp://127.0.0.1/ch2/main",
        "camB_sub": "rtsp://127.0.0.1/ch2/sub",
    }

    async def handle_device(request: web.Request) -> web.Response:
        xml = (
            '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope">'
            "<s:Body><GetServicesResponse><Service>"
            "<Namespace>http://www.onvif.org/ver10/media/wsdl</Namespace>"
            f"<XAddr>http://127.0.0.1:{request.url.port}/onvif/media</XAddr>"
            "</Service></GetServicesResponse></s:Body></s:Envelope>"
        )
        return web.Response(text=xml, content_type="application/soap+xml")

    async def handle_media(request: web.Request) -> web.Response:
        body = await request.text()
        if "GetProfiles" in body:
            # Give camB a higher-ranked 720p sub than camA's 640x360 sub to prove source filtering works.
            xml = (
                '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope">'
                "<s:Body><GetProfilesResponse>"
                '<Profiles token="camA_main"><VideoSourceConfiguration><SourceToken>srcA</SourceToken></VideoSourceConfiguration>'
                "<VideoEncoderConfiguration><Encoding>H264</Encoding><Resolution><Width>3840</Width><Height>2160</Height></Resolution></VideoEncoderConfiguration></Profiles>"
                '<Profiles token="camA_sub"><VideoSourceConfiguration><SourceToken>srcA</SourceToken></VideoSourceConfiguration>'
                "<VideoEncoderConfiguration><Encoding>H264</Encoding><Resolution><Width>640</Width><Height>360</Height></Resolution></VideoEncoderConfiguration></Profiles>"
                '<Profiles token="camB_main"><VideoSourceConfiguration><SourceToken>srcB</SourceToken></VideoSourceConfiguration>'
                "<VideoEncoderConfiguration><Encoding>H264</Encoding><Resolution><Width>3840</Width><Height>2160</Height></Resolution></VideoEncoderConfiguration></Profiles>"
                '<Profiles token="camB_sub"><VideoSourceConfiguration><SourceToken>srcB</SourceToken></VideoSourceConfiguration>'
                "<VideoEncoderConfiguration><Encoding>H264</Encoding><Resolution><Width>1280</Width><Height>720</Height></Resolution></VideoEncoderConfiguration></Profiles>"
                "</GetProfilesResponse></s:Body></s:Envelope>"
            )
            return web.Response(text=xml, content_type="application/soap+xml")
        for tok, uri in uris.items():
            if f">{tok}<" in body:
                xml = (
                    '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope">'
                    f"<s:Body><GetStreamUriResponse><MediaUri><Uri>{uri}</Uri></MediaUri></GetStreamUriResponse></s:Body></s:Envelope>"
                )
                return web.Response(text=xml, content_type="application/soap+xml")
        return web.Response(status=400)

    app = web.Application()
    app.router.add_post("/onvif/device_service", handle_device)
    app.router.add_post("/onvif/media", handle_media)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]

    try:
        sub_a = await discover_onvif_substream(
            "rtsp://admin:pw@127.0.0.1/ch1/main", main_width=3840, ports=(port,)
        )
        assert sub_a is not None
        assert sub_a.profile_token == "camA_sub"
        assert sub_a.url == "rtsp://admin:pw@127.0.0.1/ch1/sub"

        # Unmatched paired URL on multi-source device -> must return None (never guess).
        sub_unknown = await discover_onvif_substream(
            "rtsp://admin:pw@127.0.0.1/ch9/main", main_width=3840, ports=(port,)
        )
        assert sub_unknown is None
    finally:
        await runner.cleanup()


async def test_discover_onvif_substream_caps_oversized_soap_response():
    async def handle_device(request: web.Request) -> web.Response:
        xml = (
            '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope">'
            "<s:Body><GetServicesResponse><Service>"
            "<Namespace>http://www.onvif.org/ver10/media/wsdl</Namespace>"
            f"<XAddr>http://127.0.0.1:{request.url.port}/onvif/media</XAddr>"
            "</Service></GetServicesResponse></s:Body></s:Envelope>"
        )
        return web.Response(text=xml, content_type="application/soap+xml")

    async def handle_huge_media(request: web.Request) -> web.Response:
        # Valid ONVIF XML padded past the 512 KiB cap so parsing would succeed without the cap.
        padding = "x" * (_MAX_SOAP_RESPONSE_BYTES + 1024)
        xml = (
            '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope">'
            f"<s:Body><!-- {padding} --><GetProfilesResponse>"
            '<Profiles token="p1"><VideoEncoderConfiguration>'
            "<Encoding>H264</Encoding><Resolution><Width>3840</Width><Height>2160</Height></Resolution>"
            "</VideoEncoderConfiguration></Profiles>"
            '<Profiles token="p2"><VideoEncoderConfiguration>'
            "<Encoding>H264</Encoding><Resolution><Width>1280</Width><Height>720</Height></Resolution>"
            "</VideoEncoderConfiguration></Profiles>"
            "</GetProfilesResponse></s:Body></s:Envelope>"
        )
        return web.Response(text=xml, content_type="application/soap+xml")

    app = web.Application()
    app.router.add_post("/onvif/device_service", handle_device)
    app.router.add_post("/onvif/media", handle_huge_media)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]

    try:
        sub = await discover_onvif_substream(
            "rtsp://127.0.0.1/main", main_width=3840, ports=(port,)
        )
        assert sub is None
    finally:
        await runner.cleanup()


async def test_discover_onvif_substream_reads_multi_chunk_soap_response():
    """Chunked SOAP responses spanning multiple TCP writes must be read to EOF before XML parsing."""

    async def handle_device(request: web.Request) -> web.StreamResponse:
        xml = (
            '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope">'
            "<s:Body><GetServicesResponse><Service>"
            "<Namespace>http://www.onvif.org/ver10/media/wsdl</Namespace>"
            f"<XAddr>http://127.0.0.1:{request.url.port}/onvif/media</XAddr>"
            "</Service></GetServicesResponse></s:Body></s:Envelope>"
        )
        return web.Response(text=xml, content_type="application/soap+xml")

    async def handle_media(request: web.Request) -> web.StreamResponse:
        body = await request.text()
        if "GetProfiles" in body:
            xml = (
                '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope">'
                "<s:Body><GetProfilesResponse>"
                '<Profiles token="p1"><VideoEncoderConfiguration>'
                "<Encoding>H264</Encoding><Resolution><Width>3840</Width><Height>2160</Height></Resolution>"
                "</VideoEncoderConfiguration></Profiles>"
                '<Profiles token="p2"><VideoEncoderConfiguration>'
                "<Encoding>H264</Encoding><Resolution><Width>1280</Width><Height>720</Height></Resolution>"
                "</VideoEncoderConfiguration></Profiles>"
                "</GetProfilesResponse></s:Body></s:Envelope>"
            )
            resp = web.StreamResponse(status=200, headers={"Content-Type": "application/soap+xml"})
            await resp.prepare(request)
            mid = len(xml) // 2
            await resp.write(xml[:mid].encode())
            await asyncio.sleep(0.02)
            await resp.write(xml[mid:].encode())
            await resp.write_eof()
            return resp
        xml = (
            '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope">'
            "<s:Body><GetStreamUriResponse><MediaUri>"
            "<Uri>rtsp://127.0.0.1/sub</Uri>"
            "</MediaUri></GetStreamUriResponse></s:Body></s:Envelope>"
        )
        return web.Response(text=xml, content_type="application/soap+xml")

    app = web.Application()
    app.router.add_post("/onvif/device_service", handle_device)
    app.router.add_post("/onvif/media", handle_media)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]

    try:
        sub = await discover_onvif_substream(
            "rtsp://127.0.0.1/main", main_width=3840, ports=(port,)
        )
        assert sub is not None
        assert sub.url == "rtsp://127.0.0.1/sub"
    finally:
        await runner.cleanup()


async def test_aiport_routes_video2_video3_after_probe_and_falls_back_on_runtime_failure(
    tmp_path: Path, monkeypatch
):
    """Substream only takes over after readiness probe; runtime unavailability restores cam.relay."""
    gate = asyncio.Event()

    async def fake_discover(stream_url: str, *, main_width: int = 0) -> OnvifSubstream | None:
        await gate.wait()
        return OnvifSubstream(
            url=stream_url.replace("video1", "video2"),
            profile_token="media_profile2",
            width=1280,
            height=720,
            fps=10,
            bitrate_kbps=1024,
        )

    async def fake_ready(self: FlvStreamRelay, *, timeout: float = 15.0, max_failures: int = 2) -> bool:
        return True

    monkeypatch.setattr("keystone.aiport.discover_onvif_substream", fake_discover)
    monkeypatch.setattr(FlvStreamRelay, "wait_until_ready", fake_ready)
    monkeypatch.setattr(AiPortService, "_ensure_analyzer", lambda self, cam: None)

    cfg = Config(state_dir=tmp_path / "state")
    cfg.aiport.enabled = True
    cfg.aiport.camera_clock = "ALL"
    cfg.resolve_defaults()
    svc = AiPortService(cfg, expected_fingerprint="0" * 64, detector=_DummyDetector())  # type: ignore[arg-type]

    try:
        await svc._handle_onvif_stream_control(
            {
                "deviceID": "CAM_SUB",
                "streamUrl": "rtsp://127.0.0.1/media/video1",
                "width": 3840,
                "height": 2160,
                "fps": 15,
                "audio": True,
            }
        )
        cam = svc._cameras["CAM_SUB"]
        assert cam.substream_task is not None

        # Open all 3 channels before discovery completes -> start on main relay.
        await svc._handle_change_video_settings(
            {
                "deviceID": "CAM_SUB",
                "video": {
                    "video1": {
                        "avSerializer": {
                            "destinations": ["tcp://127.0.0.1:7550"],
                            "parameters": {"streamName": "s_high"},
                        }
                    },
                    "video2": {
                        "avSerializer": {
                            "destinations": ["tcp://127.0.0.1:7550"],
                            "parameters": {"streamName": "s_med"},
                        }
                    },
                    "video3": {
                        "avSerializer": {
                            "destinations": ["tcp://127.0.0.1:7550"],
                            "parameters": {"streamName": "s_low"},
                        }
                    },
                },
            }
        )
        assert cam.relay is not None
        assert set(cam.relay.active_channels) == {"video1", "video2", "video3"}

        # Let discovery + readiness probe finish -> video2/video3 migrate to substream_relay.
        gate.set()
        await cam.substream_task
        assert cam.substream_ready is True
        assert cam.substream_relay is not None
        assert cam.substream_relay._camera_clock_enabled is False
        assert cam.substream_relay.rtsp_url == "rtsp://127.0.0.1/media/video2"
        assert cam.relay.active_channels == ["video1"]
        assert set(cam.substream_relay.active_channels) == {"video2", "video3"}

        # Status merges channels and keeps bytesSent monotonic across substream stop/fallback.
        cam.relay.running = True
        cam.relay.bytes_sent = 1000
        cam.substream_relay.running = True
        cam.substream_relay.bytes_sent = 250
        st = svc.status()["pairedCameras"][0]
        assert (st["relayRunning"], st["substreamActive"], st["bytesSent"]) == (True, True, 1250)

        # Simulate runtime substream failure -> on_unavailable restores video2/video3 to cam.relay.
        assert cam.substream_relay._on_unavailable is not None
        cam.substream_relay._on_unavailable()
        assert cam.substream_fallback_task is not None
        await cam.substream_fallback_task
        assert cam.substream_relay is None
        assert cam.substream_ready is False
        assert cam.substream_url == ""
        assert set(cam.relay.active_channels) == {"video1", "video2", "video3"}
        # Cumulative substream bytes preserved so dashboard total never drops.
        assert svc.status()["pairedCameras"][0]["bytesSent"] == 1250
    finally:
        await svc._stop_camera_pipelines(svc._cameras["CAM_SUB"])


async def test_recreated_recording_relay_owns_motion_buffer_across_substream_fallback(tmp_path, monkeypatch):
    monkeypatch.setattr(FlvStreamRelay, "start", lambda self: None)
    monkeypatch.setattr("keystone.aiport.probe_vaapi_device", lambda device: True)
    cfg = Config(state_dir=tmp_path)
    cfg.aiport.enabled = True
    cfg.aiport.camera_motion_events = "auto"
    cfg.acceleration.ffmpeg_hwaccel = "none"
    cfg.acceleration.ffmpeg_transcode = "vaapi"
    cfg.acceleration.ffmpeg_transcode_rc_mode = "cqp"
    cfg.resolve_defaults()
    svc = AiPortService(cfg, expected_fingerprint="0" * 64, detector=_DummyDetector())  # type: ignore[arg-type]
    video = MotionVideoBuffer()
    video.enabled = True
    cam = PairedCameraState(
        device_id="00005E005301", stream_url="rtsp://192.0.2.10/main",
        camera_motion_selected=True, motion_video=video,
        substream_url="rtsp://192.0.2.10/sub", substream_ready=True,
    )
    svc._cameras[cam.device_id] = cam
    sink = {"avSerializer": {"destinations": ["tcp://127.0.0.1:7550"]}}
    await svc._dispatch_rpc("ChangeVideoSettings", {"deviceID": cam.device_id, "video": {"video2": sink, "video3": sink}})
    sub = cam.substream_relay
    assert cam.relay is None and sub is not None
    assert set(sub.active_channels) == {"video2", "video3"}
    assert sub.motion_video is None and sub._vaapi_transcode is None

    await svc._dispatch_rpc("ChangeVideoSettings", {"deviceID": cam.device_id, "video": {"video1": sink}})
    main = cam.relay
    assert main is not None and main.active_channels == ["video1"]
    assert main.motion_video is video
    assert main._vaapi_transcode == VaapiTranscode(
        device=cfg.acceleration.ffmpeg_device, hardware_decode=False, cqp=cfg.acceleration.ffmpeg_transcode_qp,
    )
    epoch = video.epoch
    await svc._fallback_substream_to_main(cam, sub)
    assert cam.relay is main and cam.substream_relay is None
    assert set(main.active_channels) == {"video1", "video2", "video3"}
    assert main.motion_video is video and video.epoch is epoch


async def test_aiport_keeps_main_relay_when_substream_probe_fails(tmp_path: Path, monkeypatch):
    """If the discovered substream fails readiness probe, video2/video3 never leave cam.relay."""

    async def fake_discover(stream_url: str, *, main_width: int = 0) -> OnvifSubstream | None:
        return OnvifSubstream(
            url=stream_url.replace("video1", "video2"),
            profile_token="media_profile2",
            width=1280,
            height=720,
            fps=10,
            bitrate_kbps=1024,
        )

    async def fake_fail_ready(
        self: FlvStreamRelay, *, timeout: float = 15.0, max_failures: int = 2
    ) -> bool:
        self.last_error = "500 ServerInternal"
        return False

    monkeypatch.setattr("keystone.aiport.discover_onvif_substream", fake_discover)
    monkeypatch.setattr(FlvStreamRelay, "wait_until_ready", fake_fail_ready)
    monkeypatch.setattr(AiPortService, "_ensure_analyzer", lambda self, cam: None)

    cfg = Config(state_dir=tmp_path / "state")
    cfg.aiport.enabled = True
    cfg.resolve_defaults()
    svc = AiPortService(cfg, expected_fingerprint="0" * 64, detector=_DummyDetector())  # type: ignore[arg-type]

    try:
        await svc._handle_onvif_stream_control(
            {
                "deviceID": "CAM_FAIL",
                "streamUrl": "rtsp://127.0.0.1/media/video1",
                "width": 3840,
                "height": 2160,
                "fps": 15,
            }
        )
        cam = svc._cameras["CAM_FAIL"]
        await svc._handle_change_video_settings(
            {
                "deviceID": "CAM_FAIL",
                "video": {
                    "video1": {
                        "avSerializer": {
                            "destinations": ["tcp://127.0.0.1:7550"],
                            "parameters": {"streamName": "s_high"},
                        }
                    },
                    "video2": {
                        "avSerializer": {
                            "destinations": ["tcp://127.0.0.1:7550"],
                            "parameters": {"streamName": "s_med"},
                        }
                    },
                },
            }
        )
        assert cam.substream_task is not None
        await cam.substream_task
        assert cam.substream_ready is False
        assert cam.substream_url == ""
        assert cam.substream_relay is None
        assert cam.relay is not None
        assert set(cam.relay.active_channels) == {"video1", "video2"}
    finally:
        await svc._stop_camera_pipelines(svc._cameras["CAM_FAIL"])


async def test_ui_stream_control_always_skips_onvif_substream_discovery(tmp_path: Path, monkeypatch):
    called = False

    async def fake_discover(stream_url: str, *, main_width: int = 0):
        nonlocal called
        called = True
        return None

    monkeypatch.setattr("keystone.aiport.discover_onvif_substream", fake_discover)
    monkeypatch.setattr(AiPortService, "_ensure_analyzer", lambda self, cam: None)

    cfg = Config(state_dir=tmp_path / "state")
    cfg.aiport.enabled = True
    cfg.resolve_defaults()
    svc = AiPortService(cfg, expected_fingerprint="0" * 64, detector=_DummyDetector())  # type: ignore[arg-type]

    try:
        # Even if UiStreamControl carries streamUrl without ip/port/uri, skip ONVIF discovery.
        await svc._handle_ui_stream_control(
            {
                "deviceID": "CAM_UI",
                "streamUrl": "rtsp://127.0.0.1:7447/token123",
                "width": 1920,
                "height": 1080,
                "fps": 25,
            }
        )
        cam = svc._cameras["CAM_UI"]
        assert cam.substream_task is None
        assert not called
    finally:
        await svc._stop_camera_pipelines(svc._cameras["CAM_UI"])


async def test_substream_discovery_yaml_string_coercion(tmp_path: Path, monkeypatch):
    called = False

    async def fake_discover(stream_url: str, *, main_width: int = 0):
        nonlocal called
        called = True
        return None

    monkeypatch.setattr("keystone.aiport.discover_onvif_substream", fake_discover)
    monkeypatch.setattr(AiPortService, "_ensure_analyzer", lambda self, cam: None)

    cfg = Config(state_dir=tmp_path / "state")
    cfg.aiport.enabled = True
    cfg.aiport.substream_discovery = "false"  # type: ignore[assignment]
    cfg.resolve_defaults()
    assert cfg.aiport.substream_discovery is False
    svc = AiPortService(cfg, expected_fingerprint="0" * 64, detector=_DummyDetector())  # type: ignore[arg-type]

    try:
        await svc._handle_onvif_stream_control(
            {
                "deviceID": "CAM_OFF",
                "streamUrl": "rtsp://127.0.0.1/media/video1",
                "width": 3840,
                "height": 2160,
                "fps": 15,
            }
        )
        cam = svc._cameras["CAM_OFF"]
        assert isinstance(cam, PairedCameraState)
        assert cam.substream_task is None
        assert not called
    finally:
        await svc._stop_camera_pipelines(svc._cameras["CAM_OFF"])


@pytest.mark.parametrize(
    ("global_enabled", "camera_setting", "expected_discovery", "expected_skip_logs"),
    [
        (True, "substream_discovery: false", False, 1),
        (False, "substream_discovery: true", True, 0),
        (True, 'substream_discovery: "false"', False, 1),
        (False, "substream_discovery: false", False, 0),
        (True, "name: Garden", True, 0),
        (False, "name: Garden", False, 0),
        (True, "substream_discovery: null", True, 0),
    ],
)
async def test_aiport_camera_substream_discovery_override(
    tmp_path: Path, monkeypatch, caplog, global_enabled, camera_setting,
    expected_discovery, expected_skip_logs,
):
    calls = []

    async def fake_discover(stream_url: str, *, main_width: int):
        calls.append(stream_url)

    monkeypatch.setattr("keystone.aiport.discover_onvif_substream", fake_discover)
    monkeypatch.setattr(AiPortService, "_ensure_analyzer", lambda self, cam: None)
    path = tmp_path / "config.yaml"
    path.write_text(
        f"state_dir: {tmp_path / 'state'}\n"
        "device: {enabled: false, advertise_ip: 127.0.0.1}\n"
        "aiport:\n"
        "  enabled: true\n"
        "  camera_motion_events: off\n"
        f"  substream_discovery: {str(global_enabled).lower()}\n"
        'cameras:\n  "aa:bb:cc:dd:ee:01":\n'
        f"    {camera_setting}\n",
        encoding="utf-8",
    )
    warnings: list[str] = []
    cfg = load_config(path, use_env=False, yaml_warnings=warnings)
    svc = AiPortService(cfg, expected_fingerprint="0" * 64, detector=_DummyDetector())  # type: ignore[arg-type]
    device_id = "AABBCCDDEE01"
    stream_url = "rtsp://127.0.0.1/main"
    payload = {"deviceID": device_id, "streamUrl": stream_url, "audio": False}

    try:
        with caplog.at_level("INFO", logger="keystone.aiport"):
            await svc._handle_onvif_stream_control(payload)
            if not expected_discovery:
                await svc._handle_onvif_stream_control(payload)
        task = svc._cameras[device_id].substream_task
        if task is not None:
            await task
        assert calls == ([stream_url] if expected_discovery else [])
        assert not warnings
        assert sum(
            message.startswith(f"ONVIF substream discovery disabled for camera {device_id} ")
            for message in caplog.messages
        ) == expected_skip_logs
    finally:
        await svc.stop()


@pytest.mark.parametrize("invalid_value", ['"maybe"', "3"])
def test_camera_substream_discovery_rejects_invalid_yaml_value(tmp_path: Path, invalid_value):
    path = tmp_path / "config.yaml"
    path.write_text(
        "device: {advertise_ip: 127.0.0.1}\n"
        'cameras:\n  "aa:bb:cc:dd:ee:01":\n'
        f"    substream_discovery: {invalid_value}\n",
        encoding="utf-8",
    )
    message = "cameras.aa:bb:cc:dd:ee:01.substream_discovery must be a boolean"
    with pytest.raises(ValueError, match=f"^{re.escape(message)}$"):
        load_config(path, use_env=False, yaml_warnings=[])


async def test_flv_relay_wait_until_ready_fails_fast_and_fires_on_unavailable(tmp_path: Path):
    """A failing substream relay fails wait_until_ready quickly and invokes on_unavailable."""
    import stat
    import sys

    fake_ffmpeg = tmp_path / "fail_ffmpeg.py"
    fake_ffmpeg.write_text(
        f"#!{sys.executable}\nimport sys\nsys.stderr.write('500 ServerInternal\\n')\nsys.exit(1)\n",
        encoding="utf-8",
    )
    fake_ffmpeg.chmod(fake_ffmpeg.stat().st_mode | stat.S_IXUSR)

    unavailable_fired = asyncio.Event()
    relay = FlvStreamRelay(
        ffmpeg_path=str(fake_ffmpeg),
        device_id="CAM_ERR",
        rtsp_url="rtsp://127.0.0.1/bad_sub",
        max_consecutive_failures=2,
        on_unavailable=unavailable_fired.set,
    )
    try:
        ready = await relay.wait_until_ready(timeout=5.0, max_failures=2)
        assert ready is False
        await asyncio.wait_for(unavailable_fired.wait(), timeout=2.0)
        assert relay.running is False
    finally:
        await relay.stop()


async def test_substream_probe_handoff_survives_change_video_settings_and_banks_bytes(
    tmp_path: Path, monkeypatch
):
    """Probe guard survives concurrent ChangeVideoSettings and closing video2/video3 keeps bytesSent monotonic."""
    probe_entered = asyncio.Event()
    release_probe = asyncio.Event()
    seen_timeouts: list[float] = []

    async def fake_discover(stream_url: str, *, main_width: int = 0) -> OnvifSubstream | None:
        return OnvifSubstream(
            url=stream_url.replace("video1", "video2"),
            profile_token="media_profile2",
            width=1280,
            height=720,
            fps=10,
            bitrate_kbps=1024,
        )

    async def fake_ready(
        self: FlvStreamRelay, *, timeout: float = 15.0, max_failures: int = 2
    ) -> bool:
        seen_timeouts.append(timeout)
        probe_entered.set()
        await release_probe.wait()
        return True

    monkeypatch.setattr("keystone.aiport.discover_onvif_substream", fake_discover)
    monkeypatch.setattr(FlvStreamRelay, "wait_until_ready", fake_ready)
    monkeypatch.setattr(AiPortService, "_ensure_analyzer", lambda self, cam: None)

    cfg = Config(state_dir=tmp_path / "state")
    cfg.aiport.enabled = True
    cfg.aiport.flv_audio_header_timeout = 20.0
    cfg.resolve_defaults()
    svc = AiPortService(cfg, expected_fingerprint="0" * 64, detector=_DummyDetector())  # type: ignore[arg-type]

    try:
        await svc._handle_onvif_stream_control(
            {
                "deviceID": "CAM_HANDOFF",
                "streamUrl": "rtsp://127.0.0.1/media/video1",
                "width": 3840,
                "height": 2160,
                "fps": 15,
                "audio": True,
            }
        )
        cam = svc._cameras["CAM_HANDOFF"]
        assert cam.substream_task is not None

        # Wait until probe_relay is created and inside wait_until_ready(), then hold _cameras_lock
        # while wait_until_ready() returns True and run ChangeVideoSettings with 0 substream sinks.
        # hold_probe() must keep has_local_consumers True so ChangeVideoSettings does not tear down
        # probe_relay mid-handoff.
        await asyncio.wait_for(probe_entered.wait(), timeout=2.0)
        async with svc._cameras_lock:
            release_probe.set()
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            assert cam.substream_relay is not None
            assert cam.substream_relay.has_local_consumers is True
            probe_relay = cam.substream_relay
            await svc._handle_change_video_settings(
                {
                    "deviceID": "CAM_HANDOFF",
                    "video": {
                        "video1": {
                            "avSerializer": {
                                "destinations": ["tcp://127.0.0.1:7550"],
                                "parameters": {"streamName": "s_high"},
                            }
                        },
                        "video2": {
                            "avSerializer": {
                                "destinations": ["tcp://127.0.0.1:7550"],
                                "parameters": {"streamName": "s_med"},
                            }
                        },
                        "video3": {
                            "avSerializer": {
                                "destinations": ["tcp://127.0.0.1:7550"],
                                "parameters": {"streamName": "s_low"},
                            }
                        },
                    },
                }
            )
            assert cam.substream_relay is probe_relay

        await cam.substream_task
        assert seen_timeouts == [25.0]
        assert cam.substream_ready is True
        assert cam.substream_relay is probe_relay
        assert cam.substream_relay.has_local_consumers is False
        assert set(cam.substream_relay.active_channels) == {"video2", "video3"}
        assert cam.relay is not None
        assert cam.relay.active_channels == ["video1"]

        # Closing video2 then video3 via /dev/null must bank substream bytes before remove_channel zeroes them.
        cam.relay.bytes_sent = 1000
        cam.substream_relay.bytes_sent = 400
        await svc._handle_change_video_settings(
            {
                "deviceID": "CAM_HANDOFF",
                "video": {"video2": {"avSerializer": {"destinations": ["file:///dev/null"]}}},
            }
        )
        assert svc.status()["pairedCameras"][0]["bytesSent"] == 1400
        await svc._handle_change_video_settings(
            {
                "deviceID": "CAM_HANDOFF",
                "video": {"video3": {"avSerializer": {"destinations": ["file:///dev/null"]}}},
            }
        )
        assert cam.substream_relay is None
        assert cam.substream_bytes_sent == 400
        assert svc.status()["pairedCameras"][0]["bytesSent"] == 1400
    finally:
        await svc._stop_camera_pipelines(svc._cameras["CAM_HANDOFF"])


async def test_flv_relay_audio_only_reconnects_still_trigger_on_unavailable(tmp_path: Path):
    """Audio-only FLV tags without AVC video must not reset consecutive failures."""
    import stat
    import sys

    aac_seq = build_flv_tag(0x08, b"\xaf\x00\x12\x10", 0, extended=False)
    aac_frame = build_flv_tag(0x08, b"\xaf\x01\xde\xad", 20, extended=False)
    fake_ffmpeg = tmp_path / "audio_only_ffmpeg.py"
    fake_ffmpeg.write_text(
        "\n".join(
            [
                f"#!{sys.executable}",
                "import sys",
                f"data = b'FLV\\x01\\x05\\x00\\x00\\x00\\x09\\x00\\x00\\x00\\x00' + {aac_seq!r} + {aac_frame!r}",
                "sys.stdout.buffer.write(data)",
                "sys.stdout.buffer.flush()",
                "sys.exit(1)",
            ]
        ),
        encoding="utf-8",
    )
    fake_ffmpeg.chmod(fake_ffmpeg.stat().st_mode | stat.S_IXUSR)

    unavailable_fired = asyncio.Event()
    relay = FlvStreamRelay(
        ffmpeg_path=str(fake_ffmpeg),
        device_id="CAM_AUDIO_ONLY",
        rtsp_url="rtsp://127.0.0.1/audio_only_sub",
        max_consecutive_failures=2,
        on_unavailable=unavailable_fired.set,
    )
    try:
        ready = await relay.wait_until_ready(timeout=5.0, max_failures=2)
        assert ready is False
        assert relay._stream_established is False
        await asyncio.wait_for(unavailable_fired.wait(), timeout=2.0)
        assert relay.unavailable is True
    finally:
        await relay.stop()


def test_discover_substream_default_ports_include_tapo_onvif_port(monkeypatch):
    probed: list[int] = []

    async def fake_discover_on_port(session, *, port, **kwargs):
        probed.append(port)
        return port == 2020, None

    monkeypatch.setattr("keystone.onvif_substream._discover_on_port", fake_discover_on_port)

    result = asyncio.run(discover_onvif_substream("rtsp://user:pw@192.0.2.10:554/stream1", main_width=2560))

    assert result is None
    assert probed == [80, 8000, 8080, 2020]


async def test_substream_recovers_after_coincident_outage(tmp_path: Path, monkeypatch):
    """After a coincident outage falls back to main, substream re-attaches once main recovers."""
    from keystone import aiport as aiport_mod

    discover_calls = 0

    async def fake_discover(stream_url: str, *, main_width: int = 0) -> OnvifSubstream | None:
        nonlocal discover_calls
        discover_calls += 1
        return OnvifSubstream(
            url=stream_url.replace("stream1", "stream2"),
            profile_token="profile_2",
            width=640,
            height=360,
            fps=20,
            bitrate_kbps=512,
        )

    async def fake_ready(self: FlvStreamRelay, *, timeout: float = 15.0, max_failures: int = 2) -> bool:
        return True

    monkeypatch.setattr("keystone.aiport.discover_onvif_substream", fake_discover)
    monkeypatch.setattr(FlvStreamRelay, "start", lambda self: None)
    monkeypatch.setattr(FlvStreamRelay, "wait_until_ready", fake_ready)
    monkeypatch.setattr(AiPortService, "_ensure_analyzer", lambda self, cam: None)
    monkeypatch.setattr(aiport_mod, "_SUBSTREAM_RECOVERY_OUTAGE_DELAY_S", 0.0)

    cfg = Config(state_dir=tmp_path / "state")
    cfg.aiport.enabled = True
    cfg.resolve_defaults()
    svc = AiPortService(cfg, expected_fingerprint="0" * 64, detector=_DummyDetector())  # type: ignore[arg-type]

    try:
        await svc._handle_onvif_stream_control(
            {
                "deviceID": "CAM_OUTAGE",
                "streamUrl": "rtsp://127.0.0.1:554/stream1",
                "width": 2560,
                "height": 1440,
                "fps": 20,
                "audio": False,
            }
        )
        cam = svc._cameras["CAM_OUTAGE"]
        sink = {"avSerializer": {"destinations": ["tcp://127.0.0.1:7550"], "parameters": {"streamName": "s"}}}
        await svc._handle_change_video_settings(
            {"deviceID": "CAM_OUTAGE", "video": {"video1": sink, "video2": sink, "video3": sink}}
        )
        assert cam.substream_task is not None
        await cam.substream_task
        assert cam.substream_ready is True
        assert cam.substream_relay is not None
        assert set(cam.substream_relay.active_channels) == {"video2", "video3"}
        assert discover_calls == 1

        # Simulate a coincident outage: main relay is unestablished/failing when substream falls back.
        assert cam.relay is not None
        cam.relay._stream_established = False
        cam.relay._consecutive_failures = 3
        cam.substream_recovery_failures = 2  # Prior healthy-main failures must be reset by outage.
        assert cam.substream_relay._on_unavailable is not None
        cam.substream_relay._on_unavailable()
        assert cam.substream_fallback_task is not None
        await cam.substream_fallback_task

        assert cam.substream_relay is None
        assert cam.substream_ready is False
        assert cam.substream_recovery_failures == 0
        assert set(cam.relay.active_channels) == {"video1", "video2", "video3"}
        assert cam.substream_retry_task is not None
        assert not cam.substream_retry_task.done()

        # While main is still down, discovery must not run yet, and a repeated identical
        # OnvifStreamControl must not cancel the pending recovery task.
        retry_task = cam.substream_retry_task
        await svc._handle_onvif_stream_control(
            {
                "deviceID": "CAM_OUTAGE",
                "streamUrl": "rtsp://127.0.0.1:554/stream1",
                "width": 2560,
                "height": 1440,
                "fps": 20,
                "audio": False,
            }
        )
        assert cam.substream_retry_task is retry_task
        assert not retry_task.done()
        await asyncio.sleep(0.05)
        assert discover_calls == 1

        # Main relay recovers (delivers AVC sequence header + keyframe).
        cam.relay._consecutive_failures = 0
        cam.relay._stream_established = True
        cam.relay._media_changed.set()

        await asyncio.wait_for(cam.substream_retry_task, timeout=2.0)
        assert discover_calls == 2
        assert cam.substream_ready is True
        assert cam.substream_relay is not None
        assert cam.relay.active_channels == ["video1"]
        assert set(cam.substream_relay.active_channels) == {"video2", "video3"}
    finally:
        await svc._stop_camera_pipelines(svc._cameras["CAM_OUTAGE"])


async def test_substream_healthy_main_fallback_backs_off_and_stops(tmp_path: Path, monkeypatch):
    """When main stays healthy during substream failure (#409), retries back off and eventually stop."""
    from keystone import aiport as aiport_mod

    discover_calls = 0
    probe_should_succeed = True
    sleep_delays: list[float] = []
    real_sleep = asyncio.sleep

    async def fake_discover(stream_url: str, *, main_width: int = 0) -> OnvifSubstream | None:
        nonlocal discover_calls
        discover_calls += 1
        return OnvifSubstream(
            url=stream_url.replace("stream1", "stream2"),
            profile_token="profile_2",
            width=640,
            height=360,
            fps=20,
            bitrate_kbps=512,
        )

    async def fake_ready(self: FlvStreamRelay, *, timeout: float = 15.0, max_failures: int = 2) -> bool:
        if not probe_should_succeed:
            self.last_error = "500 ServerInternal"
            return False
        return True

    async def recording_sleep(delay: float) -> None:
        sleep_delays.append(delay)
        await real_sleep(0)

    monkeypatch.setattr("keystone.aiport.discover_onvif_substream", fake_discover)
    monkeypatch.setattr(FlvStreamRelay, "start", lambda self: None)
    monkeypatch.setattr(FlvStreamRelay, "wait_until_ready", fake_ready)
    monkeypatch.setattr(AiPortService, "_ensure_analyzer", lambda self, cam: None)

    cfg = Config(state_dir=tmp_path / "state")
    cfg.aiport.enabled = True
    cfg.resolve_defaults()
    svc = AiPortService(cfg, expected_fingerprint="0" * 64, detector=_DummyDetector())  # type: ignore[arg-type]

    try:
        await svc._handle_onvif_stream_control(
            {
                "deviceID": "CAM_SINGLE",
                "streamUrl": "rtsp://127.0.0.1:554/stream1",
                "width": 2560,
                "height": 1440,
                "fps": 20,
                "audio": False,
            }
        )
        cam = svc._cameras["CAM_SINGLE"]
        sink = {"avSerializer": {"destinations": ["tcp://127.0.0.1:7550"], "parameters": {"streamName": "s"}}}
        await svc._handle_change_video_settings(
            {"deviceID": "CAM_SINGLE", "video": {"video1": sink, "video2": sink, "video3": sink}}
        )
        assert cam.substream_task is not None
        await cam.substream_task
        assert cam.substream_ready is True
        assert discover_calls == 1

        # Main stream is healthy when substream fails, and subsequent probes keep failing.
        assert cam.relay is not None
        cam.relay._stream_established = True
        cam.relay._consecutive_failures = 0
        probe_should_succeed = False
        monkeypatch.setattr(aiport_mod.asyncio, "sleep", recording_sleep)

        assert cam.substream_relay is not None and cam.substream_relay._on_unavailable is not None
        cam.substream_relay._on_unavailable()
        assert cam.substream_fallback_task is not None
        await cam.substream_fallback_task

        assert cam.substream_retry_task is not None
        await asyncio.wait_for(cam.substream_retry_task, timeout=2.0)

        assert [d for d in sleep_delays if d >= 1.0] == list(aiport_mod._SUBSTREAM_RECOVERY_BACKOFF_S)
        assert discover_calls == 1 + len(aiport_mod._SUBSTREAM_RECOVERY_BACKOFF_S)
        assert cam.substream_ready is False
        assert cam.substream_relay is None
        assert set(cam.relay.active_channels) == {"video1", "video2", "video3"}
    finally:
        await svc._stop_camera_pipelines(svc._cameras["CAM_SINGLE"])
