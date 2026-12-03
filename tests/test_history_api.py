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
