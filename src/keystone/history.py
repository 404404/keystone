"""Durable dashboard activity and AI Port event counters in the Keystone state directory."""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager, suppress
from pathlib import Path
from typing import Any

from .history_query import MINUTE_MS, RETENTION_MS, index_activity

LOG = logging.getLogger(__name__)

MAX_THUMB_ITEMS = 20


class HistoryStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        # A restored database may have broader permissions than a newly created one.
        # SQLite derives new sidecar modes from the main file, but reuses existing sidecars.
        with suppress(FileExistsError):
            path.touch(mode=0o600, exist_ok=False)
        path.chmod(0o600)
        for suffix in ("-wal", "-shm", "-journal"):
            with suppress(FileNotFoundError):
                path.with_name(path.name + suffix).chmod(0o600)
        self._lock = threading.Lock()
        self._writer = sqlite3.connect(path, timeout=0.25, check_same_thread=False)
        self._writer.execute("PRAGMA journal_mode=WAL")
        self._writer.execute("PRAGMA synchronous=NORMAL")
        self._writer.executescript("""
            CREATE TABLE IF NOT EXISTS activity (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp INTEGER NOT NULL,
                camera_id TEXT NOT NULL,
                kind TEXT NOT NULL,
                payload TEXT NOT NULL,
                worker_event INTEGER NOT NULL,
                categories INTEGER NOT NULL,
                search_text TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS activity_time ON activity(timestamp, id);
            CREATE INDEX IF NOT EXISTS activity_category ON activity(timestamp, categories);
            CREATE INDEX IF NOT EXISTS worker_events ON activity(timestamp, id) WHERE worker_event=1;
            CREATE TABLE IF NOT EXISTS camera_event_minute (
                minute_ms INTEGER NOT NULL,
                camera_id TEXT NOT NULL,
                count INTEGER NOT NULL,
                offsets TEXT NOT NULL,
                PRIMARY KEY (minute_ms, camera_id)
            ) WITHOUT ROWID;
            CREATE INDEX IF NOT EXISTS camera_minute_totals
                ON camera_event_minute(minute_ms, camera_id, count);
        """)
        self._next_cleanup = 0.0
        with self._writer:
            self._prune_if_due()

    def close(self) -> None:
        with self._lock:
            self._writer.close()

    @contextmanager
    def read_connection(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only=ON")
            yield conn

    def _prune_if_due(self) -> None:
        now = time.monotonic()
        if now < self._next_cleanup:
            return
        cutoff = int(time.time() * 1000) - RETENTION_MS
        self._writer.execute("DELETE FROM activity WHERE timestamp < ?", (cutoff,))
        self._writer.execute(
            "DELETE FROM camera_event_minute WHERE minute_ms < ?", (cutoff - cutoff % MINUTE_MS,)
        )
        self._next_cleanup = now + 3600

    async def record_async(
        self, *activities: dict[str, Any], emitted_by: str | None = None, worker_event: bool = False
    ) -> None:
        # A graceful service restart cancels producer tasks. Finish any pending write before
        # letting cancellation propagate and the runtime close the database connection.
        write = asyncio.create_task(
            asyncio.to_thread(
                self.record, *activities, emitted_by=emitted_by, worker_event=worker_event
            )
        )
        try:
            await asyncio.shield(write)
        except asyncio.CancelledError:
            await write
            raise

    def record(
        self,
        *activities: dict[str, Any],
        emitted_by: str | None = None,
        worker_event: bool = False,
    ) -> None:
        """Commit an emission and its optional feed entries together."""
        try:
            with self._lock, self._writer:
                self._prune_if_due()
                if emitted_by is not None:
                    timestamp = int(time.time() * 1000)
                    offset = timestamp % MINUTE_MS
                    self._writer.execute(
                        """INSERT INTO camera_event_minute (minute_ms, camera_id, count, offsets)
                           VALUES (?, ?, 1, json_array(?))
                           ON CONFLICT(minute_ms, camera_id) DO UPDATE SET
                           count=count+1, offsets=json_insert(offsets, '$[#]', ?)""",
                        (timestamp - offset, emitted_by, offset, offset),
                    )
                for item in activities:
                    categories, search_text = index_activity(item)
                    self._writer.execute(
                        """INSERT INTO activity
                           (timestamp, camera_id, kind, payload, worker_event, categories, search_text)
                           VALUES (?, ?, ?, ?, ?, ?, ?)""",
                        (
                            item["timestamp"],
                            item.get("cameraId", ""),
                            item.get("kind", ""),
                            json.dumps(item, separators=(",", ":")),
                            worker_event,
                            categories,
                            search_text,
                        ),
                    )
                    # Preserve the dashboard's existing limit on retained thumbnail images.
                    self._writer.execute(
                        """UPDATE activity SET payload=json_remove(payload, '$.thumbnail')
                           WHERE id=(SELECT id FROM activity ORDER BY id DESC LIMIT 1 OFFSET ?)
                             AND json_type(payload, '$.thumbnail') IS NOT NULL""",
                        (MAX_THUMB_ITEMS,),
                    )
        except (sqlite3.Error, ValueError, TypeError):
            # Dashboard storage errors must not interrupt the Protect stream or retry a delivered job.
            LOG.exception("Could not persist Keystone dashboard history")

    def latest_activity(self, limit: int = 60) -> list[dict[str, Any]]:
        with self.read_connection() as conn:
            return [
                json.loads(row[0])
                for row in conn.execute(
                    "SELECT payload FROM activity WHERE timestamp >= ? ORDER BY timestamp DESC, id DESC LIMIT ?",
                    (int(time.time() * 1000) - RETENTION_MS, limit),
                )
            ]

    def latest_events(self, limit: int = 100) -> list[dict[str, Any]]:
        with self.read_connection() as conn:
            return [
                json.loads(row[0])
                for row in conn.execute(
                    """SELECT json_remove(payload, '$.kind', '$.thumbnail', '$.audioSeconds')
                   FROM activity WHERE worker_event=1 AND timestamp >= ?
                   ORDER BY timestamp DESC, id DESC LIMIT ?""",
                    (int(time.time() * 1000) - RETENTION_MS, limit),
                )
            ]
