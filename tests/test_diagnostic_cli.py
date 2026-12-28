"""Synthetic checks for diagnostic output boundaries."""

import importlib.util
import logging
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("diagnostic_cli", ROOT / "scripts/diagnostic_cli.py")
cli = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cli)


def test_unknown_tags_are_not_echoed():
    assert cli.safe_tags(["person", "SYNTHETIC_SECRET", "SYNTHETIC_SECRET"]) == ["person", "other"]


def test_cli_errors_do_not_echo_arguments():
    for script in ("compare_yolox_targets.py", "qualify_yolox_runtime.py"):
        result = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / script), "--invalid", "SYNTHETIC_SECRET"],
            capture_output=True,
            text=True,
        )
        assert result.returncode != 0
        assert "SYNTHETIC_SECRET" not in result.stdout + result.stderr


def test_exceptions_are_not_echoed(capsys):
    def fail():
        raise ValueError("SYNTHETIC_SECRET")

    previous_disable = logging.root.manager.disable
    try:
        cli.run_safely(fail)
    except SystemExit as exc:
        assert exc.code == 1
    assert logging.root.manager.disable == previous_disable
    assert capsys.readouterr().err == "DIAGNOSTIC_FAILED\n"
