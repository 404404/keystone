"""Fail-closed checks for media tools used with independent ONVIF profiles."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import shutil
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

_DEFAULT_MANIFEST = Path("/usr/share/keystone/ffmpeg-build.json")
_DANGEROUS_LOADER_ENV = ("LD_PRELOAD", "LD_LIBRARY_PATH", "LD_AUDIT")


class ProfileMediaSecurityError(ValueError):
    """An independent profile cannot be used with an unverified media source/tool."""


def validate_profile_rtsp_url(rtsp_url: str) -> None:
    """Require an RTSP(S) locator with a numeric address, avoiding DNS rebinding."""
    try:
        parsed = urlsplit(rtsp_url)
        host = parsed.hostname
        if (
            parsed.scheme.lower() not in {"rtsp", "rtsps"}
            or not host
            or "%" in host
            or parsed.port is not None and not 1 <= parsed.port <= 65535
            or parsed.fragment
        ):
            raise ValueError
        ipaddress.ip_address(host)
    except (ValueError, TypeError):
        raise ProfileMediaSecurityError("analysis_profile_source_not_allowed") from None


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _tool_path(configured_path: str, sibling_name: str) -> Path:
    configured = Path(configured_path)
    sibling = configured.with_name(sibling_name)
    if sibling.is_file():
        return sibling.resolve(strict=True)
    found = shutil.which(sibling_name)
    if found:
        return Path(found).resolve(strict=True)
    raise ProfileMediaSecurityError("analysis_profile_media_tool_unavailable")


def verify_profile_media_tools(
    ffmpeg_path: str,
    *,
    ffprobe_path: str | None = None,
    manifest_path: Path = _DEFAULT_MANIFEST,
) -> dict[str, Any]:
    """Verify exact FFmpeg, FFprobe and libavformat hashes plus redirect policy."""
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        ffmpeg = Path(ffmpeg_path).resolve(strict=True)
        ffprobe = (
            Path(ffprobe_path).resolve(strict=True)
            if ffprobe_path
            else _tool_path(ffmpeg_path, "ffprobe")
        )
        if not isinstance(manifest, dict) or manifest.get("rtsp_redirect_policy") != "reject":
            raise ValueError
        expected = manifest.get("runtime_sha256")
        if not isinstance(expected, dict):
            raise ValueError
        if _sha256(ffmpeg) != expected.get("ffmpeg"):
            raise ValueError
        if _sha256(ffprobe) != expected.get("ffprobe"):
            raise ValueError
        libavformat = Path(str(manifest["libavformat_path"])).resolve(strict=True)
        if _sha256(libavformat) != expected.get("libavformat"):
            raise ValueError
        libraries = manifest.get("runtime_libraries_sha256")
        if not isinstance(libraries, dict) or not libraries:
            raise ValueError
        if any(_sha256(Path(path).resolve(strict=True)) != digest for path, digest in libraries.items()):
            raise ValueError
        if any(os.environ.get(name) for name in _DANGEROUS_LOADER_ENV):
            raise ValueError
        return manifest
    except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError):
        raise ProfileMediaSecurityError("analysis_profile_media_tool_unverified") from None


def profile_media_environment() -> dict[str, str]:
    """Return a subprocess environment without dynamic-loader overrides."""
    environment = dict(os.environ)
    for name in _DANGEROUS_LOADER_ENV:
        environment.pop(name, None)
    return environment
