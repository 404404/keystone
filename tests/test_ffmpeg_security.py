from __future__ import annotations

import hashlib
import json

import pytest

from keystone.ffmpeg_security import (
    ProfileMediaSecurityError,
    validate_profile_rtsp_url,
    verify_profile_media_tools,
)


@pytest.mark.parametrize(
    "url",
    [
        "rtsp://192.0.2.10:554/profile",
        "rtsps://[2001:db8::10]:322/profile",
    ],
)
def test_profile_source_accepts_only_numeric_rtsp_addresses(url):
    validate_profile_rtsp_url(url)


@pytest.mark.parametrize(
    "url",
    [
        "http://192.0.2.10/profile",
        "rtsp://camera.example/profile",
        "rtsp://camera.local/profile",
        "rtsp://[fe80::1%eth0]/profile",
        "rtsp://192.0.2.10:70000/profile",
        "rtsp://192.0.2.10/profile#fragment",
    ],
)
def test_profile_source_rejects_non_rtsp_dns_scoped_or_invalid_targets(url):
    with pytest.raises(ProfileMediaSecurityError, match="source_not_allowed"):
        validate_profile_rtsp_url(url)


def test_profile_tools_require_exact_patched_binary_and_library_hashes(tmp_path, monkeypatch):
    monkeypatch.delenv("LD_PRELOAD", raising=False)
    monkeypatch.delenv("LD_LIBRARY_PATH", raising=False)
    monkeypatch.delenv("LD_AUDIT", raising=False)
    ffmpeg = tmp_path / "ffmpeg"
    ffprobe = tmp_path / "ffprobe"
    libavformat = tmp_path / "libavformat.so.61"
    ffmpeg.write_bytes(b"pinned-ffmpeg")
    ffprobe.write_bytes(b"pinned-ffprobe")
    libavformat.write_bytes(b"pinned-libavformat")

    def sha(path):
        return hashlib.sha256(path.read_bytes()).hexdigest()

    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "rtsp_redirect_policy": "reject",
                "libavformat_path": str(libavformat),
                "runtime_sha256": {
                    "ffmpeg": sha(ffmpeg),
                    "ffprobe": sha(ffprobe),
                    "libavformat": sha(libavformat),
                },
                "runtime_libraries_sha256": {str(libavformat): sha(libavformat)},
            }
        ),
        encoding="utf-8",
    )

    observed = verify_profile_media_tools(
        str(ffmpeg), ffprobe_path=str(ffprobe), manifest_path=manifest
    )
    assert observed["rtsp_redirect_policy"] == "reject"

    ffmpeg.write_bytes(b"replaced-binary")
    with pytest.raises(ProfileMediaSecurityError, match="media_tool_unverified"):
        verify_profile_media_tools(str(ffmpeg), ffprobe_path=str(ffprobe), manifest_path=manifest)


def test_profile_tools_fail_closed_when_dynamic_loader_overrides_are_present(tmp_path, monkeypatch):
    ffmpeg = tmp_path / "ffmpeg"
    ffprobe = tmp_path / "ffprobe"
    libavformat = tmp_path / "libavformat.so.61"
    ffmpeg.write_bytes(b"ffmpeg")
    ffprobe.write_bytes(b"ffprobe")
    libavformat.write_bytes(b"libavformat")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "rtsp_redirect_policy": "reject",
                "libavformat_path": str(libavformat),
                "runtime_sha256": {
                    "ffmpeg": hashlib.sha256(ffmpeg.read_bytes()).hexdigest(),
                    "ffprobe": hashlib.sha256(ffprobe.read_bytes()).hexdigest(),
                    "libavformat": hashlib.sha256(libavformat.read_bytes()).hexdigest(),
                },
                "runtime_libraries_sha256": {
                    str(libavformat): hashlib.sha256(libavformat.read_bytes()).hexdigest()
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("LD_LIBRARY_PATH", str(tmp_path))

    with pytest.raises(ProfileMediaSecurityError, match="media_tool_unverified"):
        verify_profile_media_tools(str(ffmpeg), ffprobe_path=str(ffprobe), manifest_path=manifest)
