from __future__ import annotations

from pathlib import Path

import pytest

from scripts.verify_baseline_qualification import read_statuses

_ROWS = (
    "baseline-ruff\t0",
    "candidate-ruff\t0",
    "baseline-full\t1",
    "candidate-full\t0",
    "baseline-timer-rerun\t1",
    "candidate-timer-rerun\t0",
)


def test_baseline_qualification_requires_each_separate_result(tmp_path):
    path = tmp_path / "status.tsv"
    path.write_text("\n".join(_ROWS) + "\n", encoding="utf-8")

    statuses = read_statuses(path)

    assert statuses["baseline-full"] == 1
    assert statuses["candidate-full"] == 0
    assert statuses["baseline-timer-rerun"] == 1
    assert statuses["candidate-timer-rerun"] == 0


@pytest.mark.parametrize(
    "rows",
    [
        [],
        _ROWS[:-1],
        [*_ROWS, "candidate-full\t0"],
        [*_ROWS[:-1], "candidate-timer-rerun\tnot-a-number"],
        [*_ROWS[:-1], "unexpected\t0"],
        [*_ROWS[:3], "candidate-full\t2", *_ROWS[4:]],
    ],
)
def test_baseline_qualification_rejects_missing_duplicate_malformed_or_failed_candidate(
    tmp_path, rows
):
    path = tmp_path / "status.tsv"
    path.write_text("\n".join(rows) + ("\n" if rows else ""), encoding="utf-8")

    with pytest.raises(ValueError):
        read_statuses(path)


def test_baseline_qualification_rejects_missing_status_file(tmp_path):
    with pytest.raises(ValueError, match="missing or unreadable"):
        read_statuses(tmp_path / "missing.tsv")


def test_baseline_workflow_requires_the_complete_status_matrix():
    root = Path(__file__).resolve().parents[1]
    workflow = (root / ".github/workflows/phase1-baseline-qualification.yml").read_text()
    push_entry = (root / ".github/workflows/baseline-push-v2.yml").read_text()

    assert "codex/onvif-independent-analysis-clean" in workflow
    assert "codex/independent-analysis-camera-management" not in workflow
    assert "verify_baseline_qualification.py" in workflow
    for label in (
        "baseline-ruff",
        "candidate-ruff",
        "baseline-full",
        "candidate-full",
        "baseline-timer-rerun",
        "candidate-timer-rerun",
    ):
        assert label in workflow
    install = workflow.split("- name: Install pinned FFmpeg", 1)[1].split(
        "- name: Install baseline and candidate", 1
    )[0]
    assert 'export PATH="$RUNNER_TEMP/bin:$PATH"' in install
    assert 'test "$(command -v ffmpeg)" = "$RUNNER_TEMP/bin/ffmpeg"' in install
    assert "codex/independent-analysis-camera-management" in push_entry
    assert "uses: ./.github/workflows/phase1-baseline-qualification.yml" in push_entry
    assert "candidate_sha: ${{ github.sha }}" in push_entry
    assert "baseline_sha: 6ebdb322f4e32b20f77bed5a690a3884baf63698" in push_entry
