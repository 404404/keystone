import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location(
    "check_upstream_sync", Path(__file__).resolve().parents[1] / "scripts/check_upstream_sync.py"
)
assert spec and spec.loader
audit = importlib.util.module_from_spec(spec)
spec.loader.exec_module(audit)
relevant_pulls, safe_paths = audit.relevant_pulls, audit.safe_paths


def test_safe_paths_rejects_unsafe_names():
    assert safe_paths(b"src/a.py\0../secret\0/absolute\0src/a.py\0bad name\0") == ["src/a.py"]


def test_relevant_pulls_returns_only_numbers():
    assert relevant_pulls(
        [
            {"number": 3, "title": "OpenVINO fallback"},
            {"number": 2, "title": "Documentation"},
            {"number": 3, "title": "GPU"},
            {"number": "4", "title": "RTSP"},
        ]
    ) == [3]
