"""Independent AIO deadline observer. Never reads application configuration."""

from __future__ import annotations

import json
import math
import os
import stat
import sys
import time
from pathlib import Path

GPU_LOSS_EXIT_CODE = 75


def observe(
    pid: int, directory: Path, *, clock=time.monotonic, sleep=time.sleep, alive=None
) -> int:
    if pid <= 1:
        return GPU_LOSS_EXIT_CODE
    if alive is None:

        def alive():
            try:
                os.kill(pid, 0)
                return True
            except ProcessLookupError:
                return False

    errors = 0
    while alive():
        try:
            fd = os.open(directory / "watchdog.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_size > 256:
                    raise ValueError
                with os.fdopen(fd, "r", closefd=False) as stream:
                    deadline = json.load(stream)["deadline"]
            finally:
                os.close(fd)
            if deadline is not None:
                if type(deadline) not in (int, float) or not math.isfinite(deadline):
                    raise ValueError
                if clock() >= deadline:
                    return GPU_LOSS_EXIT_CODE
            errors = 0
        except FileNotFoundError:
            errors = 0  # No accelerated call is in flight.
        except (OSError, ValueError, KeyError, TypeError):
            errors += 1
            if errors >= 3:
                return GPU_LOSS_EXIT_CODE
        sleep(1)
    return 0


def main() -> int:
    try:
        if len(sys.argv) != 3:
            return GPU_LOSS_EXIT_CODE
        return observe(int(sys.argv[1]), Path(sys.argv[2]))
    except (OSError, ValueError):
        return GPU_LOSS_EXIT_CODE


if __name__ == "__main__":
    sys.exit(main())
