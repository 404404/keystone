"""Runtime checks used to qualify the exact AIO container filesystem."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from .config import load_config
from .ffmpeg_security import verify_profile_media_tools

_DASHBOARD_MARKERS = ("Refresh profiles", "Actual analysis frame:")
_REQUIRED_PATHS = (
    "src/keystone/aiport_profile_probe.py",
    "src/keystone/onvif_substream.py",
    "src/keystone/ffmpeg_security.py",
    "scripts/onvif_profile_verify.py",
    "scripts/rtsp_safety_smoke.py",
    "docker/aio-entrypoint.sh",
)
_REQUIRED_SYSTEM_PATHS = (
    "usr/share/doc/keystone/ffmpeg-source/keystone-rtsp-hardening.patch",
    "usr/share/doc/keystone/ffmpeg-source/copyright",
    "usr/share/doc/keystone/ffmpeg-build-dependencies.txt",
)


class AioQualificationError(RuntimeError):
    """The built AIO image is missing a required runtime component."""


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def verify_aio_image(
    app_root: Path = Path("/app"), filesystem_root: Path = Path("/")
) -> dict[str, Any]:
    """Validate the image's real modules, configuration, UI and media-tool provenance."""
    missing = [relative for relative in _REQUIRED_PATHS if not (app_root / relative).is_file()]
    missing.extend(
        relative for relative in _REQUIRED_SYSTEM_PATHS
        if not (filesystem_root / relative).is_file()
    )
    if missing:
        raise AioQualificationError("aio_required_runtime_file_missing")
    try:
        config = load_config(app_root / "config.example.yaml", use_env=False)
    except Exception:
        raise AioQualificationError("aio_example_configuration_invalid") from None
    if config.web.port != 8088 or config.aiport.enabled:
        raise AioQualificationError("aio_example_configuration_unexpected")

    dashboard_path = app_root / "src/keystone/ui/index.html"
    try:
        dashboard = dashboard_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        raise AioQualificationError("aio_dashboard_bundle_unreadable") from None
    if not dashboard.strip() or any(marker not in dashboard for marker in _DASHBOARD_MARKERS):
        raise AioQualificationError("aio_dashboard_bundle_invalid")

    manifest_path = filesystem_root / "usr/share/keystone/ffmpeg-build.json"
    try:
        media = verify_profile_media_tools(
            str(filesystem_root / "usr/bin/ffmpeg"),
            ffprobe_path=str(filesystem_root / "usr/bin/ffprobe"),
            manifest_path=manifest_path,
        )
    except Exception:
        raise AioQualificationError("aio_media_tool_build_unverified") from None
    source_dir = filesystem_root / "usr/share/doc/keystone/ffmpeg-source"
    source_hashes = media.get("source_files_sha256")
    if (
        media.get("source_package") != "ffmpeg"
        or not media.get("source_origin")
        or not media.get("source_version")
        or not media.get("built_package_version")
        or not media.get("security_assessment_date")
        or not isinstance(source_hashes, dict)
        or not source_hashes
        or not media.get("patch_sha256")
        or not media.get("build_config")
        or not isinstance(media.get("license_metadata"), dict)
    ):
        raise AioQualificationError("aio_media_tool_provenance_incomplete")
    for filename, expected_hash in source_hashes.items():
        if (
            not isinstance(filename, str)
            or Path(filename).name != filename
            or not isinstance(expected_hash, str)
        ):
            raise AioQualificationError("aio_media_source_hash_mismatch")
        source_path = source_dir / filename
        if not source_path.is_file() or _sha256(source_path) != expected_hash:
            raise AioQualificationError("aio_media_source_hash_mismatch")
    patch_path = source_dir / "keystone-rtsp-hardening.patch"
    if _sha256(patch_path) != media["patch_sha256"]:
        raise AioQualificationError("aio_media_patch_hash_mismatch")
    assessment = media.get("security_assessment")
    cve_ssrf = assessment.get("CVE-2026-107698") if isinstance(assessment, dict) else None
    cve_redirect_loop = assessment.get("CVE-2026-107696") if isinstance(assessment, dict) else None
    if not all(
        isinstance(item, dict) and item.get("debian_trixie_status") and item.get("reference")
        for item in (cve_ssrf, cve_redirect_loop)
    ) or not cve_redirect_loop.get("mitigation"):
        raise AioQualificationError("aio_media_security_assessment_missing")
    license_metadata = media["license_metadata"]
    copyright_file = license_metadata.get("copyright_file")
    source_and_patch_directory = license_metadata.get("source_and_patch_directory")
    if (
        not isinstance(copyright_file, str)
        or not Path(copyright_file).is_file()
        or not isinstance(source_and_patch_directory, str)
        or not Path(source_and_patch_directory).is_dir()
    ):
        raise AioQualificationError("aio_media_license_metadata_missing")
    hardware_accelerators = media.get("hardware_accelerators")
    if not isinstance(hardware_accelerators, list) or "vaapi" not in hardware_accelerators:
        raise AioQualificationError("aio_ffmpeg_vaapi_support_missing")
    return {
        "architecture": "linux/amd64",
        "ffmpegVersion": media.get("ffmpeg_version"),
        "ffprobeVersion": media.get("ffprobe_version"),
        "hardwareAccelerators": hardware_accelerators,
        "rtspRedirectPolicy": media.get("rtsp_redirect_policy"),
    }
