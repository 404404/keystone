import re
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("dockerfile", ["Dockerfile", "docker/Dockerfile.aio"])
def test_intel_image_is_opt_in(dockerfile):
    contents = (ROOT / dockerfile).read_text()
    stages = re.findall(r"^FROM (\S+) AS (\S+)$", contents, re.MULTILINE)
    assert stages == [
        ("python:3.12-slim-trixie", "runtime"),
        ("runtime", "cuda"),
        ("runtime", "intel"),
        ("runtime", "cpu"),
    ]

    intel = contents.split("FROM runtime AS intel\n", 1)[1].partition("FROM runtime AS cpu")[0]
    assert "sh /tmp/install-intel.sh" in intel
    assert "KEYSTONE_ACCEL_FFMPEG_HWACCEL" not in contents
    if dockerfile == "Dockerfile":
        assert re.search(r"^USER keystone$", intel, re.MULTILINE)


@pytest.mark.parametrize("dockerfile", ["Dockerfile", "docker/Dockerfile.aio"])
def test_runtime_installs_mesa_va_drivers(dockerfile):
    runtime = (ROOT / dockerfile).read_text().split(" AS runtime\n", 1)[1].split("\nFROM ", 1)[0]
    packages = runtime.split("apt-get install -y --no-install-recommends", 1)[1].split("&&", 1)[0]
    assert "mesa-va-drivers" in packages.split()


def test_intel_install_script_syntax():
    subprocess.run(["sh", "-n", ROOT / "docker/install-intel.sh"], check=True)


@pytest.mark.parametrize("variant", ["intel", "cuda"])
def test_gpu_workflow_builds_only_amd64_and_pushes_only_outside_prs(variant):
    workflow = yaml.load((ROOT / ".github/workflows/docker.yml").read_text(), Loader=yaml.BaseLoader)
    assert "pull_request" in workflow["on"]
    images = workflow["jobs"]["image"]["strategy"]["matrix"]
    assert {platform["arch"] for platform in images["platform"]} == {"amd64", "arm64"}
    assert {image["name"] for image in images["image"]} == {
        "keystone", "keystone-postgres", "keystone-aio",
    }

    job = workflow["jobs"][variant]
    assert job["runs-on"] == "ubuntu-latest"
    assert {image["name"]: image["dockerfile"] for image in job["strategy"]["matrix"]["image"]} == {
        "keystone": "Dockerfile",
        "keystone-aio": "docker/Dockerfile.aio",
    }
    actions = {step.get("uses"): step["with"] for step in job["steps"] if "with" in step}
    metadata = actions["docker/metadata-action@v5"]
    assert metadata["flavor"] == f"suffix=-{variant},onlatest=true"
    assert metadata["tags"].splitlines() == [
        "type=edge,branch=main",
        "type=semver,pattern={{version}}",
        "type=semver,pattern={{major}}.{{minor}}",
        "type=sha",
    ]
    build = actions["docker/build-push-action@v6"]
    assert build["target"] == variant
    assert build["platforms"] == "linux/amd64"
    assert build["tags"] == "${{ steps.meta.outputs.tags }}"
    assert build["push"] == "${{ github.event_name != 'pull_request' }}"
    assert build["cache-from"] == f"type=gha,scope=${{{{ env.IMAGE }}}}-amd64-{variant}"
    assert f"scope={{0}}-amd64-{variant}" in build["cache-to"]


@pytest.mark.parametrize("dockerfile", ["Dockerfile", "docker/Dockerfile.aio"])
def test_cuda_stage_installs_gpu_wheels_and_leaves_provider_choice_to_the_user(dockerfile):
    contents = (ROOT / dockerfile).read_text()
    cuda = contents.split("FROM runtime AS cuda\n", 1)[1].partition("\nFROM ")[0]
    assert "pip uninstall -y onnxruntime" in cuda
    assert "-r /tmp/cuda-requirements.txt" in cuda
    assert "ldconfig" in cuda
    assert "NVIDIA_VISIBLE_DEVICES=all" in cuda
    # Unraid passes blank template fields, which would hide an image default.
    assert "KEYSTONE_ACCEL_PROVIDER" not in contents
