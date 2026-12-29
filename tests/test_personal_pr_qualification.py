"""Verify the personal PR qualification boundary and required results."""

import copy
import os
import subprocess
from pathlib import Path

import pytest
import yaml

from scripts.check_personal_pr_source import valid_source

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
SHA = "a" * 40
REPO = "404404/keystone"


def workflow(name):
    return yaml.load((WORKFLOWS / name).read_text(), Loader=yaml.BaseLoader)


def event(branch="integration/r23-upstream-sync"):
    return {
        "pull_request": {
            "head": {"ref": branch, "sha": SHA, "repo": {"full_name": REPO}},
            "base": {"ref": "develop", "repo": {"full_name": REPO}},
        }
    }


@pytest.mark.parametrize("branch", ["feature/new", "integration/r23-sync", "fix/nested/issue"])
def test_personal_source_accepts_internal_branches(branch):
    assert valid_source(event(branch), REPO, "pull_request", SHA, SHA)


@pytest.mark.parametrize("branch", ["main", "feature", "feature/", "other/fix", "Feature/new"])
def test_personal_source_rejects_other_branches(branch):
    assert not valid_source(event(branch), REPO, "pull_request", SHA, SHA)


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("head", "repo", "full_name"), "other/keystone"),
        (("base", "repo", "full_name"), "other/keystone"),
        (("base", "ref"), "main"),
        (("head", "sha"), "b" * 40),
        (("head", "sha"), None),
    ],
)
def test_personal_source_rejects_mismatched_event(path, value):
    payload = copy.deepcopy(event())
    target = payload["pull_request"]
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    assert not valid_source(payload, REPO, "pull_request", SHA, SHA)


@pytest.mark.parametrize(
    ("repository", "kind", "requested", "checked_out"),
    [
        ("other/keystone", "pull_request", SHA, SHA),
        (REPO, "pull_request_target", SHA, SHA),
        (REPO, "pull_request", "b" * 40, SHA),
        (REPO, "pull_request", SHA, "b" * 40),
        (REPO, "pull_request", "not-a-sha", "not-a-sha"),
    ],
)
def test_personal_source_rejects_wrong_identity_or_sha(repository, kind, requested, checked_out):
    assert not valid_source(event(), repository, kind, requested, checked_out)


@pytest.mark.parametrize("payload", [None, {}, {"pull_request": None}, {"pull_request": {}}])
def test_personal_source_fails_closed(payload):
    assert not valid_source(payload, REPO, "pull_request", SHA, SHA)


def test_personal_workflow_guards_and_builds():
    data = workflow("personal-pr-amd64-qualification.yml")
    jobs = data["jobs"]
    assert data["on"]["pull_request"]["branches"] == ["develop"]
    assert "pull_request_target" not in data["on"]
    assert data["permissions"] == {"contents": "read"}
    guard = jobs["source-guard"]["if"]
    for term in (
        "github.event_name == 'pull_request'",
        "github.repository == '404404/keystone'",
        "head.repo.full_name == '404404/keystone'",
        "base.ref == 'develop'",
        "'feature/'",
        "'integration/'",
        "'fix/'",
    ):
        assert term in guard
    assert jobs["personal-required-result"]["if"] == "always() && " + guard
    docker = workflow("docker.yml")["jobs"]
    assert docker["personal-handoff"]["if"] == guard
    assert " ".join(docker["gate"]["if"].split()) == " ".join(("${{ !( " + guard + " ) }}").split())
    assert jobs["personal-qualification"]["with"]["source_sha"] == (
        "${{ github.event.pull_request.head.sha }}"
    )
    assert jobs["personal-qualification"]["with"]["personal_qualification"] == "true"
    assert jobs["personal-linux-amd64-baseline"]["needs"] == "source-guard"
    variants = jobs["personal-aio-variants"]
    assert variants["strategy"]["matrix"]["variant"] == ["cpu", "intel"]
    steps = str(variants["steps"])
    for term in (
        "--platform linux/amd64",
        "--target",
        "--load",
        "qualify_r21_runtime.py",
        "qualify_personal_aio.sh",
        "qualify_profile_restart.sh",
        "qualify_profile_browser.sh",
    ):
        assert term in steps
    assert "--push" not in steps and "docker login" not in steps
    assert set(jobs["personal-required-result"]["needs"]) == {
        "source-guard",
        "personal-qualification",
        "personal-linux-amd64-baseline",
        "personal-aio-variants",
    }
    for name in ("image", "intel", "cuda"):
        assert docker[name]["needs"] == "gate"


@pytest.mark.parametrize("bad", ["failure", "skipped", "cancelled", "neutral", ""])
@pytest.mark.parametrize("field", ["SOURCE_RESULT", "CI_RESULT", "BASELINE_RESULT", "AIO_RESULT"])
def test_required_result_rejects_non_success(bad, field):
    job = workflow("personal-pr-amd64-qualification.yml")["jobs"]["personal-required-result"]
    command = job["steps"][0]["run"]
    env = {
        **os.environ,
        **dict.fromkeys(("SOURCE_RESULT", "CI_RESULT", "BASELINE_RESULT", "AIO_RESULT"), "success"),
    }
    assert subprocess.run(["bash", "-c", command], env=env, capture_output=True).returncode == 0
    env[field] = bad
    assert subprocess.run(["bash", "-c", command], env=env, capture_output=True).returncode != 0


def test_personal_ci_covers_required_checks():
    jobs = workflow("ci.yml")["jobs"]
    assert "personal_qualification" in jobs["home-assistant-app"]["if"]
    assert "personal_qualification" in jobs["aio-image-qualification"]["if"]
    assert "ci_safe_pytest.py" in str(jobs["lint-and-test"]["steps"])
    assert jobs["lint-and-test"]["strategy"]["matrix"]["python-version"] == ["3.12", "3.13"]
    assert set(jobs["personal-required-result"]["needs"]) == {
        "compose-setup",
        "lint-and-test",
        "dashboard",
    }
    dashboard = str(jobs["dashboard"]["steps"])
    for command in (
        "npm ci",
        "npm run typecheck",
        "npm run lint",
        "npm test",
        "npm run build",
        "browser-smoke",
        "DASHBOARD_BUNDLE_MISMATCH",
    ):
        assert command in dashboard
