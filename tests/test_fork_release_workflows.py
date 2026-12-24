"""Guard the fork's formal release path independently of Preview publishing."""

import runpy
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"


def workflow(name):
    # BaseLoader preserves the YAML 1.2 spelling of the 'on' key.
    return yaml.load((WORKFLOWS / name).read_text(), Loader=yaml.BaseLoader)


def test_full_release_requires_macos_and_homebrew_but_preview_stays_fast():
    ci = workflow("ci.yml")
    full = workflow("ci-push.yml")
    preview = workflow("ci-push-v2.yml")
    brew = workflow("homebrew.yml")
    assert full["jobs"]["full-ci"]["with"]["linux_amd64_preview"] == "false"
    assert preview["jobs"]["full-ci"]["with"]["linux_amd64_preview"] == (
        "${{ github.ref_name != 'codex/r2-1-inference-policy' && github.ref_name != 'feature/r2.2-preview-ocr' }}"
    )
    assert preview["jobs"]["homebrew-qualification"]["uses"] == "./.github/workflows/homebrew.yml"
    assert preview["jobs"]["homebrew-qualification"]["if"] == (
        "${{ github.ref_name == 'codex/r2-1-inference-policy' || github.ref_name == 'feature/r2.2-preview-ocr' }}"
    )
    assert "macos-test" in ci["jobs"]["aio-image-qualification"]["needs"]
    assert "needs.macos-test.result == 'success'" in ci["jobs"]["aio-image-qualification"]["if"]
    assert full["jobs"]["homebrew-qualification"]["uses"] == "./.github/workflows/homebrew.yml"
    assert "workflow_call" in brew["on"]
    assert set(brew["jobs"]) == {"generate", "smoke-test"}
    assert brew["jobs"]["smoke-test"]["needs"] == "generate"
    assert "HOMEBREW_TAP_TOKEN" not in (WORKFLOWS / "homebrew.yml").read_text()


def test_release_listens_to_full_main_ci_and_fork_only():
    ci = workflow("ci-push.yml")
    release = workflow("release.yml")
    assert ci["name"] == "Cross-platform CI"
    assert ci["on"]["pull_request"]["branches"] == ["main"]
    assert ci["jobs"]["full-ci"]["with"]["linux_amd64_preview"] == "false"
    assert release["on"]["workflow_run"]["workflows"] == [ci["name"]]
    assert release["on"]["workflow_run"]["branches"] == ["main"]
    assert "404404/keystone" in release["jobs"]["release"]["if"]
    assert "github.event.workflow_run.event == 'push'" in release["jobs"]["release"]["if"]
    assert "homebrew" not in str(release["jobs"]).lower()


def test_formal_docker_has_no_floating_or_upstream_tags():
    docker = workflow("docker.yml")
    assert set(docker["on"]) == {"pull_request", "workflow_dispatch"}
    assert docker["jobs"]["image"]["env"]["IMAGE"] == "ghcr.io/404404/${{ matrix.image.name }}"
    assert docker["jobs"]["image"]["needs"] == "gate"
    for name in ("intel", "cuda"):
        assert docker["jobs"][name]["needs"] == "gate"
    text = (WORKFLOWS / "docker.yml").read_text()
    assert "type=semver,pattern={{version}}" in text
    assert "latest=false" in text
    assert "onlatest=true" not in text
    assert "ghcr.io/seearms" not in text


def test_qualification_rejects_other_refs_and_shas(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    validate = runpy.run_path(str(ROOT / "scripts" / "verify-fork-release.py"))["validate_run"]
    sha = "a" * 40
    run = {
        "path": ".github/workflows/ci-push.yml",
        "event": "push",
        "head_branch": "main",
        "head_sha": sha,
        "status": "completed",
        "conclusion": "success",
        "head_repository": {"full_name": "404404/keystone"},
    }
    assert validate(run, sha)
    for key, value in (
        ("path", ".github/workflows/ci-push-v2.yml"),
        ("event", "pull_request"),
        ("head_branch", "preview"),
        ("head_sha", "b" * 40),
        ("status", "in_progress"),
        ("conclusion", "failure"),
        ("head_repository", {"full_name": "other/keystone"}),
    ):
        assert not validate({**run, key: value}, sha)


def test_homebrew_intel_reuses_python_without_forcing_dependency_links():
    brew = (WORKFLOWS / "homebrew.yml").read_text()
    assert "brew list --versions python@3.13" in brew
    assert "HOMEBREW_NO_INSTALL_UPGRADE=1 brew install python@3.13" in brew
    assert "brew install --overwrite" not in brew
    assert "/Library/Frameworks/Python.framework/Versions/" in brew
    assert "brew unlink " in brew
    assert "HOMEBREW_NO_INSTALL_FROM_API=1" in brew
    assert "39711b4251548e58ae254d29bafc8f059c2164cd" in brew
    assert "b7eb7cc73ecf110095eed2e21ee6d4095c24b7e7" in brew
    assert "HOMEBREW_MAKE_JOBS=2" in brew
    assert "HOMEBREW_DOWNLOAD_CONCURRENCY=2" in brew
    assert "test -z \"$(brew missing 404404/keystone/keystone)\"" in brew
    assert "HOMEBREW_NO_INSTALL_UPGRADE=1 brew install 404404/keystone/keystone" in brew
    assert "brew install --build-from-source" not in brew
    assert "brew test 404404/keystone/keystone" in brew


def test_generated_formula_supports_pinned_intel_homebrew():
    generator = (ROOT / "scripts" / "generate-brew-formula.py").read_text()
    brew = (WORKFLOWS / "homebrew.yml").read_text()
    assert 'formula_opt_bin("python@3.13")' in generator
    assert 'formula_opt_bin("postgresql@18")' in generator
    assert 'Formula["#{name}"].opt_bin' in brew
