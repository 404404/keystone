"""Independent AIO deadline observer. Never reads application configuration."""

from __future__ import annotations

import json
import math
import os
import stat
import sys
import time
from pathlib import Path

from .gpu_restart_history import record_gpu_restart

GPU_LOSS_EXIT_CODE = 75
OBSERVER_ERROR_EXIT_CODE = 76


def observe(
    pid: int, directory: Path, *, clock=time.monotonic, sleep=time.sleep, alive=None
) -> int:
    if pid <= 1:
        return OBSERVER_ERROR_EXIT_CODE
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
                return OBSERVER_ERROR_EXIT_CODE
        sleep(1)
    return 0


def main() -> int:
    try:
        if len(sys.argv) != 3:
            return OBSERVER_ERROR_EXIT_CODE
        code = observe(int(sys.argv[1]), Path(sys.argv[2]))
        if code == GPU_LOSS_EXIT_CODE:
            history = os.environ.get("KEYSTONE_NATIVE_WATCHDOG_HISTORY")
            if history:
                try:
                    record_gpu_restart(Path(history) / "gpu-device-loss.json", limit=1024, native=True)
                except (OSError, ValueError, TypeError, ImportError):
                    # Never print a path or raw exception from the observer.
                    pass
        return code
    except (OSError, ValueError):
        return OBSERVER_ERROR_EXIT_CODE


if __name__ == "__main__":
    sys.exit(main())
