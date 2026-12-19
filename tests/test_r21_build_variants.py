"""Local image build commands must never publish or start containers."""

import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "build-r21-variants.sh"


@pytest.mark.parametrize("variant,targets", [("cpu", ["cpu"]), ("intel", ["intel"]), ("both", ["cpu", "intel"])])
def test_local_build_targets(tmp_path, variant, targets):
    docker = tmp_path / "docker"
    docker.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$CALLS"\n')
    docker.chmod(0o755)
    calls = tmp_path / "calls"
    env = {**os.environ, "PATH": f"{tmp_path}:/usr/bin:/bin", "CALLS": str(calls)}
    subprocess.run(["sh", str(SCRIPT), variant], env=env, check=True)
    commands = calls.read_text().splitlines()
    assert len(commands) == len(targets)
    for command, target in zip(commands, targets, strict=True):
        assert command.startswith("buildx build --load --platform linux/amd64 ")
        assert f"--target {target} " in command
        assert "--push" not in command


def test_unknown_build_variant_is_rejected():
    result = subprocess.run(["sh", str(SCRIPT), "unknown"], capture_output=True, check=False)
    assert result.returncode == 2
