"""Keep personal PR qualification scoped, complete and read-only."""

from pathlib import Path

import yaml

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"


def workflow(name):
    return yaml.load((WORKFLOWS / name).read_text(), Loader=yaml.BaseLoader)


def test_legacy_personal_pr_qualification_remains_scoped():
    data = workflow("personal-pr-amd64-qualification.yml")
    assert data["on"]["pull_request"]["branches"] == ["develop"]
    assert data["permissions"] == {"contents": "read"}
    for name in ("qualification", "aio-variants"):
        guard = data["jobs"][name]["if"]
        assert "github.repository == '404404/keystone'" in guard
        assert "head.repo.full_name == '404404/keystone'" in guard
        assert "head.ref == 'feature/r22-enhanced-preview'" in guard
    assert data["jobs"]["qualification"]["with"]["source_sha"] == (
        "${{ github.event.pull_request.head.sha }}"
    )
    assert data["jobs"]["aio-variants"]["strategy"]["matrix"]["variant"] == ["cpu", "intel"]


def test_r221_qualification_requires_exact_head_and_all_results():
    data = workflow("personal-pr-amd64-qualification.yml")
    jobs = data["jobs"]
    guard = jobs["source-guard"]["if"]
    for term in (
        "github.repository == '404404/keystone'",
        "head.repo.full_name == '404404/keystone'",
        "head.ref == 'feature/r221-gpu-runtime-reliability'",
        "base.ref == 'develop'",
        "github.event_name == 'pull_request'",
    ):
        assert term in guard
    assert "pull_request_target" not in str(data["on"])
    assert jobs["r221-qualification"]["with"]["source_sha"] == (
        "${{ github.event.pull_request.head.sha }}"
    )
    assert jobs["r221-qualification"]["with"]["personal_qualification"] == "true"
    assert jobs["r221-linux-amd64-baseline"]["needs"] == "source-guard"
    variants = jobs["r221-aio-variants"]
    assert variants["strategy"]["matrix"]["variant"] == ["cpu", "intel"]
    steps = str(variants["steps"])
    for term in ("--platform linux/amd64", "--target", "--load", "qualify_r21_runtime.py",
                 "qualify_personal_aio.sh", "qualify_profile_restart.sh", "qualify_profile_browser.sh"):
        assert term in steps
    assert "--push" not in steps and "docker login" not in steps
    required = jobs["r221-required-result"]
    assert set(required["needs"]) == {
        "source-guard", "r221-qualification", "r221-linux-amd64-baseline", "r221-aio-variants"
    }
    assert str(required["steps"]).count("= success") == 4


def test_personal_ci_covers_required_checks_without_platform_only_jobs():
    jobs = workflow("ci.yml")["jobs"]
    assert "personal_qualification" in jobs["home-assistant-app"]["if"]
    assert "personal_qualification" in jobs["aio-image-qualification"]["if"]
    assert "ci_safe_pytest.py" in str(jobs["lint-and-test"]["steps"])
    assert "3.12" in str(jobs["lint-and-test"]) and "3.13" in str(jobs["lint-and-test"])
    assert set(jobs["personal-required-result"]["needs"]) == {"compose-setup", "lint-and-test", "dashboard"}
    assert str(jobs["personal-required-result"]["steps"]).count("= success") == 3
    dashboard = str(jobs["dashboard"]["steps"])
    for command in ("npm ci", "build", "test"):
        assert command in dashboard
    docker = workflow("docker.yml")["jobs"]
    assert "feature/r221-gpu-runtime-reliability" in docker["gate"]["if"]
    assert "head.repo.full_name" in docker["gate"]["if"]
    assert "base.ref" in docker["gate"]["if"]
    for name in ("image", "intel", "cuda"):
        assert docker[name]["needs"] == "gate"
