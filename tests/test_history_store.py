from __future__ import annotations

import asyncio
import stat
import threading
import time
from contextlib import closing
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from keystone.aiport import AiPortService, PairedCameraState
from keystone.config import Config
from keystone.history import MAX_THUMB_ITEMS, RETENTION_MS, HistoryStore
from keystone.history_query import HistoryQuery, query_history


def test_reopen_restricts_database_and_existing_sidecars(tmp_path: Path) -> None:
    path = tmp_path / "activity.sqlite3"
    with closing(HistoryStore(path)) as store:
        store.record({"kind": "caption", "timestamp": int(time.time() * 1000)})
        # Keep the first connection open so SQLite reuses these same WAL and SHM files.
        files = [path, path.with_name(path.name + "-wal"), path.with_name(path.name + "-shm")]
        for file in files:
            file.chmod(0o644)
        with closing(HistoryStore(path)) as reopened:
            assert [stat.S_IMODE(file.stat().st_mode) for file in files] == [0o600] * 3
            assert reopened.latest_activity()[0]["kind"] == "caption"


def test_store_retention_and_legacy_event_shape(tmp_path: Path) -> None:
    path = tmp_path / "activity.sqlite3"
    store = HistoryStore(path)
    assert (path.stat().st_mode & 0o077) == 0
    now_ms = int(time.time() * 1000)
    store.record({"timestamp": now_ms - RETENTION_MS - 60_000, "kind": "caption"})
    for i in range(MAX_THUMB_ITEMS + 2):
        store.record(
            {
                "timestamp": now_ms,
                "kind": "stt",
                "type": "speechToText",
                "eventId": str(i),
                "thumbnail": "data:image/jpeg;base64,AAAA",
                "audioSeconds": 1,
            },
            worker_event=True,
        )
    store.close()

    restored = HistoryStore(path)
    try:
        items = restored.latest_activity()
        assert len(items) == MAX_THUMB_ITEMS + 2
        assert all("thumbnail" in i for i in items[:MAX_THUMB_ITEMS])
        assert all("thumbnail" not in i for i in items[MAX_THUMB_ITEMS:])
        assert restored.latest_events(1) == [
            {"timestamp": now_ms, "type": "speechToText", "eventId": str(MAX_THUMB_ITEMS + 1)}
        ]
        with restored.read_connection() as conn:
            assert conn.execute("SELECT count(*) FROM activity").fetchone()[0] == len(items)
    finally:
        restored.close()


async def test_smart_and_audio_messages_survive_restart(tmp_path: Path) -> None:
    path = tmp_path / "activity.sqlite3"
    store = HistoryStore(path)
    service = AiPortService(
        Config(state_dir=tmp_path).resolve_defaults(), expected_fingerprint="", history=store
    )
    cam = PairedCameraState(device_id="test-camera", stream_url="")
    person = {"edgeType": "enter", "descriptors": [{"objectType": "person"}]}
    await service._emit_smart_event(cam, person)  # disconnected
    service._send_msg = AsyncMock(return_value=1)
    await service._emit_smart_event(cam, person)
    await service._emit_smart_event(cam, {"edgeType": "moving"})
    await service._emit_smart_event(cam, {"edgeType": "leave"})
    await service._emit_audio_event(cam, {"alrmSpeak": "enter", "eventId": 12})
    await service._emit_audio_event(cam, {"alrmSpeak": "leave", "eventId": 12})
    assert (cam.events_emitted, cam.audio_events_emitted) == (3, 2)
    store.close()

    restored = HistoryStore(path)
    try:
        result = query_history(restored, HistoryQuery.parse({"range": "1h"}))
        assert result["cameraCounts"] == {"test-camera": 5}
        assert sorted(i["kind"] for i in result["items"]) == ["audio", "detection"]
        detection = next(item for item in result["items"] if item["kind"] == "detection")
        assert detection["tags"] == ["person"]
        assert restored.latest_events() == []
    finally:
        restored.close()


async def test_shutdown_finishes_pending_history_write(tmp_path: Path, monkeypatch) -> None:
    store = HistoryStore(tmp_path / "activity.sqlite3")
    entered = threading.Event()
    release = threading.Event()
    original = store.record

    def slow_record(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        original(*args, **kwargs)

    monkeypatch.setattr(store, "record", slow_record)
    write = asyncio.create_task(
        store.record_async({"kind": "face", "timestamp": int(time.time() * 1000)})
    )
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        write.cancel()
        await asyncio.sleep(0)
        assert not write.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await write
        assert len(store.latest_activity()) == 1
    finally:
        release.set()
        store.close()


def test_camera_minute_totals_preserve_exact_boundaries(tmp_path: Path, monkeypatch) -> None:
    base = 1_800_000_000_000  # aligned to a minute
    with closing(HistoryStore(tmp_path / "activity.sqlite3")) as store:
        for offset in (99, 100, 100, 59_999, 60_000, 119_999, 120_000, 120_100, 120_101):
            seconds = (base + offset) / 1000
            monkeypatch.setattr(time, "time", lambda seconds=seconds: seconds)
            store.record(emitted_by="camera-a")
        store.record(emitted_by="camera-b")
        with store.read_connection() as conn:
            assert conn.execute("SELECT count(*) FROM camera_event_minute").fetchone()[0] == 4

        def counts(start: int, end: int):
            query = HistoryQuery(base + start, base + end, "all", "", 50, None)
            return query_history(store, query)["cameraCounts"]

        assert counts(100, 120_100) == {"camera-a": 7}
        assert counts(100, 100) == {"camera-a": 2}
        assert counts(120_101, 120_101) == {"camera-a": 1, "camera-b": 1}
        assert counts(119_999, 120_000) == {"camera-a": 2}
        assert counts(101, 120) == {}
