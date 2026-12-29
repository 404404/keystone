"""Shared GPU restart history for the application and its AIO observer."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path

_LOCAL_LOCK = threading.Lock()


@contextmanager
def _history_lock(path: Path):
    if os.name != "posix":
        # AIO is Linux-only. Other platforms still serialize local threads.
        with _LOCAL_LOCK:
            yield
        return
    import fcntl

    lock = os.open(path.with_suffix(".lock"), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield
    finally:
        os.close(lock)


def record_gpu_restart(path: Path, *, limit: int = 20, native: bool = False) -> list[int]:
    # The independent observer can race the Python watchdog during a hang.
    # Serialize updates across processes, and coalesce the same native exit.
    path.parent.mkdir(parents=True, exist_ok=True)
    with _history_lock(path):
        try:
            fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        except FileNotFoundError:
            data = {}
        else:
            try:
                with os.fdopen(fd, "r") as stream:
                    data = json.load(stream)
            except (ValueError, TypeError):
                data = {}
        if not isinstance(data, dict):
            data = {}
        history = [int(t) for t in data.get("restarts", []) if type(t) in (int, float)]
        now = time.time_ns() // 1_000_000
        last_native = data.get("lastNativeExitMs")
        duplicate = native and type(last_native) is int and 0 <= now - last_native < 5000
        if not duplicate:
            history.append(now)
        history = sorted(history)[-max(20, limit) :]
        payload = {"restarts": history}
        if native:
            payload["lastNativeExitMs"] = last_native if duplicate else now
        elif type(last_native) is int:
            payload["lastNativeExitMs"] = last_native
        fd, tmp = tempfile.mkstemp(prefix=".gpu-restart-", dir=path.parent)
        try:
            with os.fdopen(fd, "w") as stream:
                json.dump(payload, stream)
            os.replace(tmp, path)
        finally:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass
        return history
