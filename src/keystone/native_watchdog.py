"""Bounded observation of native accelerator calls that Python cannot cancel."""

from __future__ import annotations

import json
import os
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path


@dataclass
class _Call:
    label: str
    stage: str
    started: float
    timeout: float
    reported: bool = False


class NativeCallMonitor:
    """One observer thread per process, regardless of the number of native calls.

    A timeout never releases a caller's slot or cancels its native work. Only a
    call that is still running after the grace period can request a restart.
    """

    def __init__(
        self,
        on_stall: Callable[[str, str], None],
        *,
        clock: Callable[[], float] = time.monotonic,
        autostart: bool = True,
        grace: float = 5.0,
        external_armed: Callable[[], bool] = lambda: False,
    ) -> None:
        self._on_stall = on_stall
        self._clock = clock
        self._autostart = autostart
        self._grace = grace
        self._external_armed = external_armed
        self._published = False
        self._condition = threading.Condition()
        self._calls: dict[object, _Call] = {}
        self._thread: threading.Thread | None = None
        self._last_stall: dict[str, str] = {}

    def _publish(self) -> None:
        # A separate AIO process can still observe this deadline if a native
        # extension holds the GIL. The directory is private and ephemeral.
        directory = os.environ.get("KEYSTONE_NATIVE_WATCHDOG_DIR")
        if not directory:
            return
        path = Path(directory)
        deadlines = [c.started + c.timeout + self._grace for c in self._calls.values()]
        payload = json.dumps({"deadline": min(deadlines) if deadlines else None})
        temp = path / "watchdog.tmp"
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        try:
            with os.fdopen(fd, "w", closefd=False) as stream:
                stream.write(payload)
        finally:
            os.close(fd)
        os.replace(temp, path / "watchdog.json")
        self._published = True

    @contextmanager
    def track(self, label: str, stage: str, timeout: float) -> Iterator[None]:
        token = object()
        with self._condition:
            self._calls[token] = _Call(label, stage, self._clock(), timeout)
            if self._external_armed():
                try:
                    self._publish()
                except OSError:
                    del self._calls[token]
                    raise RuntimeError("native watchdog registration failed") from None
            if self._autostart and self._thread is None:
                self._thread = threading.Thread(
                    target=self._watch, name="native-call-watchdog", daemon=True
                )
                try:
                    self._thread.start()
                except Exception:
                    self._thread = None
                    del self._calls[token]
                    raise
            self._condition.notify_all()
        try:
            yield
        finally:
            with self._condition:
                self._calls.pop(token, None)
                if self._published:
                    self._publish()
                self._condition.notify_all()

    def _watch(self) -> None:
        while True:
            with self._condition:
                if not self._calls:
                    self._condition.wait(timeout=30.0)
                    if not self._calls:
                        self._thread = None
                        return
                else:
                    self._condition.wait(timeout=1.0)
            self.poll()

    def poll(self) -> None:
        """Check outstanding calls. Also usable with a deterministic test clock."""
        with self._condition:
            now = self._clock()
            due = []
            for token, call in self._calls.items():
                if not call.reported and now - call.started >= call.timeout + self._grace:
                    call.reported = True
                    due.append((token, call.label, call.stage))
        for token, label, stage in due:
            with self._condition:
                if token not in self._calls:
                    continue
                self._last_stall[label] = stage
            self._on_stall(label, stage)

    @staticmethod
    def _external_status() -> str:
        directory = os.environ.get("KEYSTONE_NATIVE_WATCHDOG_DIR")
        if not directory:
            return "disabled"
        try:
            fd = os.open(Path(directory) / "observer.status", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            try:
                import stat

                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_size > 32:
                    return "unknown"
                value = os.read(fd, 32).decode("ascii").strip()
            finally:
                os.close(fd)
        except (OSError, UnicodeError):
            return "unknown"
        return value if value in {"running", "restarting", "degraded"} else "unknown"

    def status(self, label: str) -> dict[str, object]:
        with self._condition:
            now = self._clock()
            calls = [c for c in self._calls.values() if c.label == label]
            return {
                "active": len(calls),
                "oldestMs": round(max((now - c.started for c in calls), default=0) * 1000),
                "overdue": any(now - c.started >= c.timeout for c in calls),
                "lastStallStage": self._last_stall.get(label),
                "externalObserver": self._external_status(),
            }
