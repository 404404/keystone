from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_python_ci_suites_use_module_invocation_for_repo_imports():
    workflow = (ROOT / ".github/workflows/ci.yml").read_text()

    assert workflow.count("python -m pytest -v") == 2
    assert "\n          pytest -v " not in workflow
