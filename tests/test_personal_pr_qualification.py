"""Keep the personal PR qualification read-only and bound to the exact head."""

from pathlib import Path

import yaml

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"


def test_personal_pr_qualification_is_scoped_and_read_only():
    workflow = yaml.load(
        (WORKFLOWS / "personal-pr-amd64-qualification.yml").read_text(), Loader=yaml.BaseLoader
    )
    assert workflow["on"]["pull_request"]["branches"] == ["develop"]
    assert workflow["permissions"] == {"contents": "read"}
    for job in workflow["jobs"].values():
        guard = job["if"]
        assert "github.repository == '404404/keystone'" in guard
        assert "head.repo.full_name == '404404/keystone'" in guard
        assert "head.ref == 'feature/r22-enhanced-preview'" in guard
        assert job.get("permissions", {"contents": "read"}) == {"contents": "read"}
    qualification = workflow["jobs"]["qualification"]
    assert qualification["with"]["source_sha"] == "${{ github.event.pull_request.head.sha }}"
    variants = workflow["jobs"]["aio-variants"]
    assert variants["strategy"]["matrix"]["variant"] == ["cpu", "intel"]
    steps = str(variants["steps"])
    assert "--platform linux/amd64" in steps
    assert "--target" in steps and "--load" in steps
    assert "--push" not in steps and "docker login" not in steps
    assert "qualify_package_cpu.py" in steps
    assert "qualify_profile_restart.sh" in steps
