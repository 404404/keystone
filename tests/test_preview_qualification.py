from __future__ import annotations

import pytest

from scripts.verify_preview_qualification import require_job_result, select_qualification_run

_REPO = "404404/keystone"
_BRANCH = "codex/independent-analysis-camera-management"
_SHA = "a" * 40
_PATH = ".github/workflows/preview-linux-amd64-push-v2.yml"


def _workflow(**overrides):
    return {
        "id": 1234,
        "path": _PATH,
        "state": "active",
        **overrides,
    }


def _run(**overrides):
    return {
        "id": 5678,
        "workflow_id": 1234,
        "event": "push",
        "head_branch": _BRANCH,
        "head_sha": _SHA,
        "head_repository": {"full_name": _REPO},
        "status": "completed",
        "conclusion": "success",
        "created_at": "2026-12-10T10:00:00Z",
        "run_attempt": 1,
        **overrides,
    }


def test_selects_only_successful_run_for_exact_workflow_repository_ref_and_sha():
    run = select_qualification_run(
        _workflow(),
        {
            "workflow_runs": [
                _run(id=1, head_sha="b" * 40),
                _run(id=2, event="workflow_dispatch"),
                _run(id=3, head_branch="other-branch"),
                _run(id=4, workflow_id=9999),
                _run(id=5, head_repository={"full_name": "seeARMS/keystone"}),
                _run(id=6),
            ]
        },
        workflow_path=_PATH,
        repository=_REPO,
        branch=_BRANCH,
        source_sha=_SHA,
    )

    assert run == 6


@pytest.mark.parametrize(
    "workflow",
    [
        _workflow(path=".github/workflows/other.yml"),
        _workflow(state="disabled_manually"),
        _workflow(id="1234"),
    ],
)
def test_rejects_wrong_or_inactive_workflow_identity(workflow):
    with pytest.raises(ValueError, match="workflow identity"):
        select_qualification_run(
            workflow,
            {"workflow_runs": [_run()]},
            workflow_path=_PATH,
            repository=_REPO,
            branch=_BRANCH,
            source_sha=_SHA,
        )


def test_rejects_latest_failed_run_instead_of_reusing_older_success():
    with pytest.raises(ValueError, match="latest exact candidate workflow run"):
        select_qualification_run(
            _workflow(),
            {
                "workflow_runs": [
                    _run(id=1),
                    _run(
                        id=2,
                        created_at="2026-12-10T10:05:00Z",
                        conclusion="failure",
                    ),
                ]
            },
            workflow_path=_PATH,
            repository=_REPO,
            branch=_BRANCH,
            source_sha=_SHA,
        )


def test_rejects_missing_exact_run():
    with pytest.raises(ValueError, match="no run exists"):
        select_qualification_run(
            _workflow(),
            {"workflow_runs": [_run(head_sha="b" * 40)]},
            workflow_path=_PATH,
            repository=_REPO,
            branch=_BRANCH,
            source_sha=_SHA,
        )


def test_requires_the_named_reusable_workflow_gate_job_to_succeed():
    require_job_result(
        {
            "run_id": 5678,
            "total_count": 2,
            "jobs": [
                {"name": "preview / tests", "status": "completed", "conclusion": "success"},
                {
                    "name": "preview / required-result",
                    "status": "completed",
                    "conclusion": "success",
                },
            ],
        },
        required_job="required-result",
        expected_run_id=5678,
    )


@pytest.mark.parametrize(
    "jobs_response",
    [
        {"run_id": 12, "total_count": 1, "jobs": []},
        {
            "run_id": 12,
            "total_count": 1,
            "jobs": [{"name": "compare", "status": "completed", "conclusion": "failure"}],
        },
        {
            "run_id": 12,
            "total_count": 2,
            "jobs": [{"name": "compare", "status": "completed", "conclusion": "success"}],
        },
    ],
)
def test_rejects_missing_failed_or_incomplete_required_job(jobs_response):
    with pytest.raises(ValueError):
        require_job_result(
            jobs_response,
            required_job="compare",
            expected_run_id=12,
        )
