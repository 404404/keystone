"""The history dashboard queries the full selected window, including older pages."""

import time
from contextlib import closing
from pathlib import Path

import pytest
from aiohttp.test_utils import TestClient, TestServer

from keystone.history import HistoryStore
from keystone.web_ui import create_status_app


async def test_history_pages_filters_and_counts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    now = int(time.time())
    monkeypatch.setattr(time, "time", lambda: now)
    stamp = now * 1000
    hour = 3_600_000
    with closing(HistoryStore(tmp_path / "history.sqlite")) as store:
        for index in range(53):
            store.record(
                {
                    "kind": "detection",
                    "cameraId": "cam-a",
                    "description": f"Person {index}",
                    "timestamp": stamp,
                },
                emitted_by="cam-a",
            )
        store.record(
            {
                "kind": "caption",
                "cameraId": "cam-b",
                "description": "Parcel",
                "tags": ["box"],
                "plates": {"plates": [{"plate": "_10%"}]},
                "timestamp": stamp - hour,
            },
            worker_event=True,
        )
        store.record({"kind": "audio", "audioType": "alrmBark", "timestamp": stamp - hour - 1})
        store.record({"kind": "face", "timestamp": stamp - 9 * 24 * hour})

        app = create_status_app(lambda: {}, history=store)
        async with TestClient(TestServer(app)) as client:

            async def get_history(**params):
                response = await client.get("/api/history", params=params)
                assert response.status == 200
                return await response.json()

            first = await get_history(range="1h")
            assert first["matched"] == 54
            assert first["counts"] == {
                "all": 54,
                "detection": 53,
                "caption": 1,
                "lpr": 1,
                "audio": 0,
                "face": 0,
                "package": 1,
            }
            assert first["cameraCounts"] == {"cam-a": 53}
            assert len(first["items"]) == 50
            assert first["nextCursor"]

            # Simulate a new event arriving and the hour boundary moving during pagination.
            monkeypatch.setattr(time, "time", lambda: now + 60)
            store.record({"kind": "detection", "timestamp": stamp + 60_000})
            second = await get_history(range="1h", cursor=first["nextCursor"])
            assert second["nextCursor"] is None
            assert second["matched"] == first["matched"]
            ids = [r["historyId"] for page in (first, second) for r in page["items"]]
            assert len(ids) == len(set(ids)) == 54
            assert second["items"][-1]["kind"] == "caption"

            plate = await get_history(category="lpr", q="_10%")
            assert plate["matched"] == 1 and plate["items"][0]["description"] == "Parcel"
            assert plate["counts"]["all"] == 56
            assert plate["cameraCounts"] == first["cameraCounts"]
            assert (await get_history(q="dog bark"))["matched"] == 1
            assert (await get_history(range="7d", category="face"))["matched"] == 0
            assert (await get_history(range="30d", category="face"))["matched"] == 1
            for params in (
                {"range": "forever"},
                {"category": "duck"},
                {"limit": "-1"},
                {"limit": "101"},
                {"cursor": "bad"},
                {"cursor": f"{stamp + hour}.{stamp}.1"},
                {"cursor": "1.2." + "9" * 32},
                {"q": "x" * 513},
            ):
                assert (await client.get("/api/history", params=params)).status == 400

            # Idle writers may still have expired records pending the next cleanup.
            monkeypatch.setattr(time, "time", lambda: now + 31 * 24 * 3600)
            expired = await get_history(range="30d", cursor=first["nextCursor"])
            assert expired["items"] == [] and expired["matched"] == 0


async def test_volume_outage_falls_back_to_live_then_replays(tmp_path: Path):
    with closing(HistoryStore(tmp_path / "activity.sqlite")) as store:
        stamp = int(time.time() * 1000)
        old = {"kind": "caption", "timestamp": stamp - 1000, "description": "Archived"}
        live = {"kind": "caption", "timestamp": stamp, "description": "During outage"}
        store.record(old, emitted_by="cam", worker_event=True)
        app = create_status_app(lambda: {}, lambda: [live], lambda: [live], history=store)
        async with TestClient(TestServer(app)) as client:
            store._writer.execute("PRAGMA query_only=ON")
            store.record(live, emitted_by="cam", worker_event=True)
            assert (await client.get("/api/history")).status == 503
            for route in ("events", "activity"):
                assert (await (await client.get(f"/api/{route}")).json())[route] == [live]
            assert "During outage" in (await (await client.get("/")).text())

            store._writer.execute("PRAGMA query_only=OFF")
            store.record(emitted_by="cam")
            page = await (await client.get("/api/history")).json()
            assert [row["description"] for row in page["items"]] == ["During outage", "Archived"]
            assert page["cameraCounts"] == {"cam": 3}
            assert page["incomplete"] is False


async def test_rejected_item_preserves_live_feed_and_later_writes(tmp_path: Path):
    path = tmp_path / "activity.sqlite"
    stamp = int(time.time() * 1000)
    with closing(HistoryStore(path)) as store:
        store._writer.execute(
            """CREATE TRIGGER reject_one BEFORE INSERT ON activity WHEN NEW.kind='rejected'
               BEGIN SELECT RAISE(ABORT, 'test payload rejected'); END"""
        )
        bad = {"kind": "rejected", "timestamp": stamp - 100}
        good = {"kind": "face", "timestamp": stamp}
        ring = [bad]
        app = create_status_app(lambda: {}, lambda: [], lambda: ring, history=store)
        async with TestClient(TestServer(app)) as client:
            store.record(bad, emitted_by="cam")
            store.record(good, emitted_by="cam")
            ring.insert(0, good)
            assert (await client.get("/api/history")).status == 503
            assert (await (await client.get("/api/activity")).json())["activity"] == [good, bad]
            ring.pop()  # the live ring no longer holds the rejected entry
            page = await (await client.get("/api/history")).json()
            assert page["incomplete"] and page["cameraCounts"] == {"cam": 1}
            assert [row["kind"] for row in page["items"]] == ["face"]
    with closing(HistoryStore(path)) as restarted:
        app = create_status_app(lambda: {}, history=restarted)
        async with TestClient(TestServer(app)) as client:
            assert (await (await client.get("/api/history")).json())["incomplete"]


def test_shutdown_replays_transiently_failed_writes(tmp_path: Path):
    path = tmp_path / "history.sqlite"
    stamp = int(time.time() * 1000)
    with closing(HistoryStore(path)) as store:
        store._writer.execute("PRAGMA query_only=ON")
        store.record({"kind": "caption", "timestamp": stamp})
        store._writer.execute("PRAGMA query_only=OFF")
    with closing(HistoryStore(path)) as restarted:
        assert [row["timestamp"] for row in restarted.latest_activity()] == [stamp]


async def test_overflow_reports_gap_and_keeps_recent_buffered_writes(tmp_path, monkeypatch):
    monkeypatch.setattr("keystone.history._MAX_RETRIES", 1)
    with closing(HistoryStore(tmp_path / "history.sqlite")) as store:
        now = int(time.time() * 1000)
        ring = [{"timestamp": now - 1, "kind": "caption"}, {"timestamp": now, "kind": "face"}]
        store._writer.execute("PRAGMA query_only=ON")
        for item in ring:
            store.record(item, emitted_by="cam")
        store._writer.execute("PRAGMA query_only=OFF")
        store.record(emitted_by="cam")
        app = create_status_app(lambda: {}, lambda: [], lambda: ring, history=store)
        async with TestClient(TestServer(app)) as client:
            assert (await client.get("/api/history")).status == 503
            ring.pop(0)
            page = await (await client.get("/api/history")).json()
            assert page["incomplete"] and page["cameraCounts"] == {"cam": 2}
            assert [item["kind"] for item in page["items"]] == ["face"]
