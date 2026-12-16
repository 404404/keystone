import os
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
INSTALL_SCRIPT = REPO / "scripts" / "install-playwright-chromium.sh"


def _fake_npx(tmp_path: Path) -> tuple[Path, Path]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "npx-calls"
    executable = bin_dir / "npx"
    executable.write_text(
        "#!/usr/bin/env bash\n"
        "printf '%s\\n' \"$*\" >> \"$PLAYWRIGHT_INSTALL_TEST_CALLS\"\n"
        "count=$(wc -l < \"$PLAYWRIGHT_INSTALL_TEST_CALLS\")\n"
        "if ((count <= PLAYWRIGHT_INSTALL_TEST_FAIL_ATTEMPTS)); then exit 23; fi\n",
        encoding="utf-8",
    )
    executable.chmod(0o755)
    return bin_dir, calls


def _run_installer(tmp_path: Path, *, fail_attempts: int) -> tuple[subprocess.CompletedProcess[str], Path]:
    bin_dir, calls = _fake_npx(tmp_path)
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "PLAYWRIGHT_INSTALL_TEST_CALLS": str(calls),
        "PLAYWRIGHT_INSTALL_TEST_FAIL_ATTEMPTS": str(fail_attempts),
        "PLAYWRIGHT_INSTALL_RETRY_DELAY_SECONDS": "0",
    }
    result = subprocess.run(
        ["bash", str(INSTALL_SCRIPT)],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    return result, calls


def test_playwright_install_retries_transient_failure_without_skipping(tmp_path):
    result, calls = _run_installer(tmp_path, fail_attempts=1)

    assert result.returncode == 0
    assert calls.read_text(encoding="utf-8").splitlines() == [
        "playwright install --with-deps chromium",
        "playwright install --with-deps chromium",
    ]
    assert "PLAYWRIGHT_CHROMIUM_INSTALL_OK attempt=2" in result.stdout


def test_playwright_install_fails_when_all_bounded_attempts_fail(tmp_path):
    result, calls = _run_installer(tmp_path, fail_attempts=3)

    assert result.returncode == 23
    assert len(calls.read_text(encoding="utf-8").splitlines()) == 3
    assert "failed after 3 attempts" in result.stderr
    assert "PLAYWRIGHT_CHROMIUM_INSTALL_OK" not in result.stdout


def test_aio_browser_qualification_resolves_installer_from_web_directory():
    workflow = (REPO / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    step = workflow.split(
        "- name: Install Chromium for the real Analyzer browser qualification", 1
    )[1].split("\n      - ", 1)[0]

    assert "working-directory: web" in step
    assert "bash ../scripts/install-playwright-chromium.sh" in step
