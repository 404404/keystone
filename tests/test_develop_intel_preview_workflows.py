"""Protect the personal develop Preview path without widening upstream publishing."""
import subprocess
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"


def workflow(name):
    return yaml.load((WORKFLOWS / name).read_text(), Loader=yaml.BaseLoader)


def test_develop_qualification_is_fork_scoped():
    for name, job in (
        ("ci-push-v2.yml", "full-ci"),
        ("baseline-push-v2.yml", "baseline-qualification"),
        ("preview-linux-amd64-push-v2.yml", "preview-qualification"),
    ):
        data = workflow(name)
        assert "develop" in data["on"]["push"]["branches"]
        assert data["jobs"][job]["if"] == "${{ github.ref_name != 'develop' || github.repository == '404404/keystone' }}"
    ci = workflow("ci-push-v2.yml")["jobs"]
    assert "github.repository == '404404/keystone'" in ci["docker-amd64"]["if"]
    assert "github.ref_name == 'develop'" in ci["docker-amd64"]["if"]
    assert "github.repository == '404404/keystone'" in ci["full-ci"]["with"]["linux_amd64_preview"]
    assert "github.ref_name == 'develop'" not in ci["homebrew-qualification"]["if"]


def test_develop_publisher_requires_same_sha_and_provenance_for_both_variants():
    data = workflow("preview-publisher.yml")
    validate = data["jobs"]["validate-release-ref"]
    steps = str(validate["steps"])
    assert "404404/keystone" in steps and "develop" in steps
    assert '--source-sha "$source_sha"' in steps
    assert "docker-amd64" in steps and "verify_baseline_qualification.py" in steps
    assert "git merge-base --is-ancestor" in steps
    intel = data["jobs"]["publish-r21-intel"]
    assert "== 'develop'" in intel["if"]
    assert "publish" in intel["needs"]
    assert "--target intel" in str(intel["steps"])
    assert "verify-attestation" in str(intel["steps"])
    assert "verify_aio_image" in str(intel["steps"])
    assert "preview-$SOURCE_SHA-intel" in str(intel["steps"])


def test_preview_publisher_shell_syntax():
    data = workflow("preview-publisher.yml")
    for job in data["jobs"].values():
        for step in job.get("steps", []):
            if "run" in step:
                result = subprocess.run(["bash", "-n"], input=step["run"], text=True, capture_output=True)
                assert result.returncode == 0, (step.get("name"), result.stderr)
