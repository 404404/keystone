"""Record the actual CI media executables and fail if required codecs are absent."""

import hashlib
import json
import shutil
import subprocess
from pathlib import Path


def media_tool_identity(name: str) -> dict[str, str]:
    executable = shutil.which(name)
    if executable is None:
        raise SystemExit(f"{name} is required")
    path = Path(executable).resolve()
    version = subprocess.check_output([str(path), "-version"], text=True).splitlines()[0]
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    return {"path": str(path), "version": version, "sha256": digest}


def main() -> None:
    tools = {name: media_tool_identity(name) for name in ("ffmpeg", "ffprobe")}
    encoders = subprocess.check_output(["ffmpeg", "-hide_banner", "-encoders"], text=True)
    for codec in ("libx264", "libx265"):
        if codec not in encoders:
            raise SystemExit(f"ffmpeg encoder {codec} is required")
    print(json.dumps(tools, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
