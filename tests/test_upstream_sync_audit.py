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


def test_github_metadata_tracks_merged_and_watched_items(monkeypatch):
    def fake_api(path):
        if path.endswith("releases/latest"):
            return {"tag_name": "v2.3"}
        if "state=open" in path:
            return [{"number": 505, "title": "GPU fallback"}]
        if "state=closed" in path:
            return [{"number": 490, "merged_at": "date", "merge_commit_sha": "a" * 40}]
        if "/issues/" in path:
            return {"state": "open", "pull_request": {}}
        if "/pulls/" in path:
            return {"merged_at": None}
        return {"default_branch": "main"}

    monkeypatch.setattr(audit, "api", fake_api)
    result = audit.github_metadata(["a" * 40])
    assert result["upstream_default_branch"] == "main"
    assert result["latest_release"] == "v2.3"
    assert result["related_open_prs"] == [505]
    assert result["new_merged_prs"] == [490]
    assert set(result["watched_items"]) == {"438", "505", "536"}
    assert all(not item["merged"] for item in result["watched_items"].values())
    assert not result["merged_pr_scan_truncated"]


def test_github_metadata_rejects_malformed_responses(monkeypatch):
    import pytest

    monkeypatch.setattr(audit, "api", lambda _: None)
    with pytest.raises(ValueError):
        audit.github_metadata([])
