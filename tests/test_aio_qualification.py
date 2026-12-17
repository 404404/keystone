from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path

import pytest

from keystone.aio_qualification import AioQualificationError, verify_aio_image

ROOT = Path(__file__).resolve().parents[1]


def _valid_aio_tree(tmp_path: Path) -> tuple[Path, Path]:
    app_root = tmp_path / "app"
    filesystem_root = tmp_path
    for relative in (
        "src/keystone/aiport_profile_probe.py",
        "src/keystone/onvif_substream.py",
        "src/keystone/ffmpeg_security.py",
        "scripts/onvif_profile_verify.py",
        "scripts/rtsp_safety_smoke.py",
        "docker/aio-entrypoint.sh",
        "src/keystone/ui/index.html",
    ):
        path = app_root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("synthetic runtime file", encoding="utf-8")
    shutil.copyfile(ROOT / "config.example.yaml", app_root / "config.example.yaml")
    (app_root / "src/keystone/ui/index.html").write_text(
        "Refresh profiles Actual analysis frame:", encoding="utf-8"
    )

    source_doc = filesystem_root / "usr/share/doc/keystone/ffmpeg-source"
    source_doc.mkdir(parents=True)
    (source_doc / "copyright").write_text("synthetic license metadata", encoding="utf-8")
    (source_doc / "source.dsc").write_text("synthetic source metadata", encoding="utf-8")
    (source_doc / "keystone-rtsp-hardening.patch").write_text("patch", encoding="utf-8")
    (source_doc.parent / "ffmpeg-build-dependencies.txt").write_text(
        "build-essential=1", encoding="utf-8"
    )

    binary_root = filesystem_root / "usr/bin"
    binary_root.mkdir(parents=True)
    ffmpeg = binary_root / "ffmpeg"
    ffprobe = binary_root / "ffprobe"
    libavformat = filesystem_root / "usr/lib/libavformat.so.61"
    libavformat.parent.mkdir(parents=True)
    ffmpeg.write_bytes(b"synthetic ffmpeg")
    ffprobe.write_bytes(b"synthetic ffprobe")
    libavformat.write_bytes(b"synthetic libavformat")

    def sha(path: Path) -> str:
        return hashlib.sha256(path.read_bytes()).hexdigest()

    manifest_path = filesystem_root / "usr/share/keystone/ffmpeg-build.json"
    manifest_path.parent.mkdir(parents=True)
    manifest_path.write_text(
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
                "source_package": "ffmpeg",
                "source_origin": "synthetic Debian archive",
                "source_version": "7:7.1.6-0+deb13u1",
                "built_package_version": "7:7.1.6-0+deb13u1+keystone1",
                "source_files_sha256": {"source.dsc": sha(source_doc / "source.dsc")},
                "patch_sha256": sha(source_doc / "keystone-rtsp-hardening.patch"),
                "ffmpeg_version": "synthetic ffmpeg",
                "ffprobe_version": "synthetic ffprobe",
                "build_config": "--enable-shared --enable-libdrm",
                "hardware_accelerators": ["vdpau", "vaapi"],
                "security_assessment_date": "2026-12-09",
                "security_assessment": {
                    "CVE-2026-107698": {
                        "debian_trixie_status": "fixed in Debian Trixie",
                        "reference": "https://security-tracker.debian.org/tracker/CVE-2026-107698",
                    },
                    "CVE-2026-107696": {
                        "debian_trixie_status": "vulnerable in Debian Trixie",
                        "mitigation": "reject RTSP redirects",
                        "reference": "https://security-tracker.debian.org/tracker/CVE-2026-107696",
                    },
                },
                "license_metadata": {
                    "copyright_file": str(source_doc / "copyright"),
                    "source_and_patch_directory": str(source_doc),
                },
            }
        ),
        encoding="utf-8",
    )
    return app_root, filesystem_root


def test_aio_qualification_accepts_complete_image_tree(tmp_path, monkeypatch):
    monkeypatch.delenv("LD_PRELOAD", raising=False)
    monkeypatch.delenv("LD_LIBRARY_PATH", raising=False)
    monkeypatch.delenv("LD_AUDIT", raising=False)
    app_root, filesystem_root = _valid_aio_tree(tmp_path)

    result = verify_aio_image(app_root, filesystem_root)

    assert result["architecture"] == "linux/amd64"
    assert result["hardwareAccelerators"] == ["vdpau", "vaapi"]
    assert result["rtspRedirectPolicy"] == "reject"


@pytest.mark.parametrize(
    "defect,expected",
    [
        ("module", "aio_required_runtime_file_missing"),
        ("config", "aio_example_configuration_invalid"),
        ("dashboard", "aio_dashboard_bundle_invalid"),
    ],
)
def test_aio_qualification_fails_for_missing_module_invalid_config_or_bundle(
    tmp_path, monkeypatch, defect, expected
):
    monkeypatch.delenv("LD_PRELOAD", raising=False)
    monkeypatch.delenv("LD_LIBRARY_PATH", raising=False)
    monkeypatch.delenv("LD_AUDIT", raising=False)
    app_root, filesystem_root = _valid_aio_tree(tmp_path)

    if defect == "module":
        (app_root / "src/keystone/aiport_profile_probe.py").unlink()
    elif defect == "config":
        (app_root / "config.example.yaml").write_text("web: [", encoding="utf-8")
    else:
        (app_root / "src/keystone/ui/index.html").write_text(
            "wrong dashboard bundle", encoding="utf-8"
        )

    with pytest.raises(AioQualificationError, match=expected):
        verify_aio_image(app_root, filesystem_root)


def test_aio_qualification_rejects_tampered_ffmpeg_patch(tmp_path, monkeypatch):
    monkeypatch.delenv("LD_PRELOAD", raising=False)
    monkeypatch.delenv("LD_LIBRARY_PATH", raising=False)
    monkeypatch.delenv("LD_AUDIT", raising=False)
    app_root, filesystem_root = _valid_aio_tree(tmp_path)
    patch_path = (
        filesystem_root
        / "usr/share/doc/keystone/ffmpeg-source/keystone-rtsp-hardening.patch"
    )
    patch_path.write_text("changed patch", encoding="utf-8")

    with pytest.raises(AioQualificationError, match="aio_media_patch_hash_mismatch"):
        verify_aio_image(app_root, filesystem_root)


def test_aio_qualification_requires_runtime_vaapi_support(tmp_path, monkeypatch):
    monkeypatch.delenv("LD_PRELOAD", raising=False)
    monkeypatch.delenv("LD_LIBRARY_PATH", raising=False)
    monkeypatch.delenv("LD_AUDIT", raising=False)
    app_root, filesystem_root = _valid_aio_tree(tmp_path)
    manifest_path = filesystem_root / "usr/share/keystone/ffmpeg-build.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["hardware_accelerators"] = ["vdpau"]
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(AioQualificationError, match="aio_ffmpeg_vaapi_support_missing"):
        verify_aio_image(app_root, filesystem_root)
