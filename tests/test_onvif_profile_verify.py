from __future__ import annotations

import json

from keystone.onvif_substream import OnvifProfile, OnvifProfileStream
from scripts.onvif_profile_verify import discovery_status, profile_report


def test_profile_report_omits_rtsp_locator_and_keeps_declared_and_observed_separate():
    option = OnvifProfileStream(
        profile=OnvifProfile(
            token="profile-1",
            encoding="H264",
            width=2560,
            height=1440,
            fps=20,
            bitrate_kbps=4096,
            source_token="source-1",
            name="Main",
            has_audio=True,
        ),
        rtsp_url="rtsp://camera-user:camera-password@192.0.2.10/stream",
        matches_paired_stream=True,
    )
    report = profile_report(
        option,
        {
            "tcp": {
                "status": "playable",
                "observed": {"codec": "h264", "width": 2560, "height": 1440, "fps": 19.8},
                "mediaPackets": 10,
                "keyFrameObserved": True,
                "decodedFrames": 1,
            },
            "udp": {"status": "not_observed", "mediaPackets": 0, "keyFrameObserved": False, "decodedFrames": 0},
        },
        paired_reference=option,
    )
    encoded = json.dumps(report)
    assert "camera-user" not in encoded
    assert "camera-password" not in encoded
    assert "rtsp://" not in encoded
    assert report["declared"]["bitrateKbps"] == 4096
    assert report["observed"]["fps"] == 19.8
    assert report["status"] == "playable"
    assert report["transports"]["tcp"]["keyFrameObserved"] is True


def test_discovery_status_distinguishes_auth_rejection_from_unverified_source():
    assert discovery_status([], [{"action": "GetProfiles", "httpStatus": 401}]) == (
        "authentication_rejected"
    )
    assert discovery_status([], [{"action": "GetProfiles", "httpStatus": 200}]) == (
        "onvif_reached_no_verified_source"
    )


def test_discovery_status_reports_found_profiles_even_after_digest_challenge():
    option = OnvifProfileStream(
        profile=OnvifProfile("profile-1", "H264", 1280, 720, 15, 2048),
        rtsp_url="rtsp://192.0.2.10/substream",
    )
    assert discovery_status(
        [option],
        [
            {"action": "GetProfiles", "httpStatus": 401},
            {"action": "GetProfiles", "httpStatus": 200},
        ],
    ) == "profiles_found"
