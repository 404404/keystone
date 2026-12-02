from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from keystone.config import Config
from keystone.ram_tags import RamTagVocabulary
from keystone.vlm import VisionResult
from keystone.wildlife import WildlifeResult
from keystone.worker import WorkerService

VECTOR = [1.0] + [0.0] * 767


@pytest.fixture
def worker(tmp_path):
    config = Config(state_dir=tmp_path)
    config.controller.host = "controller.local"
    config.vision.max_frames = 1
    service = WorkerService(
        config,
        SimpleNamespace(mac="abc"),
        SimpleNamespace(
            enabled=True,
            describe=AsyncMock(return_value=VisionResult(description="Motion in the yard.")),
        ),
        SimpleNamespace(
            embed_image_crops=AsyncMock(side_effect=lambda frame, boxes: [VECTOR for _ in boxes])
        ),
        RamTagVocabulary(),
        SimpleNamespace(notify=AsyncMock()),
        client_ssl_context=None,
        media_fingerprint="",
    )
    service._post_ram_callback = AsyncMock()
    service._post_json_callback = AsyncMock()
    service._fetch_bytes = AsyncMock(return_value=b"media")
    service._extract_frame = AsyncMock(return_value=b"frame")
    return service


async def execute(worker, command, payload):
    await worker.submit({"command": command, "payload": payload})
    job = worker._queue.get_nowait()
    await worker._execute(job)


@pytest.mark.parametrize("video", [True, False])
async def test_segment_routes(worker, video):
    if video:
        target = ":7445/segment-video"
        payload = {
            "videoUrl": "/internal/aiprocessors/video/export?start=10000&format=ubv",
            "timestamp": 12500,
        }
    else:
        target = ":7445/segment-url"
        payload = {"imageUrl": "/internal/files/image"}
        worker.detector = SimpleNamespace(
            detect=AsyncMock(
                return_value=[
                    SimpleNamespace(object_type="person", box_norm=(0.1, 0.2, 0.4, 0.9)),
                    SimpleNamespace(object_type="animal", box_norm=(0.5, 0.6, 0.7, 0.8)),
                ]
            )
        )
    await execute(
        worker, "RequestAI", {"targetUri": target, "resUrl": "/result", "payload": payload}
    )
    url, data = worker._post_json_callback.await_args.args
    assert url.endswith("/result")
    person = data["results"][0]
    assert person["embedding"] == VECTOR and person["reidEmbedding"] == [50.0] + [0.0] * 1023
    assert person["reidModel"] == "keystone-clip-reid-v1" and person["objectType"] == "person"
    if video:
        worker._extract_frame.assert_awaited_once_with(b"media", 2.5)
        assert "format=mp4" in worker._fetch_bytes.await_args.args[0]
        assert person["bbox"] == [0, 0, 1, 1]
    else:
        worker._extract_frame.assert_not_awaited()
        assert person["bbox"] == [0.1, 0.2, 0.4, 0.9]
        assert person["contour"] == [[0.1, 0.2], [0.4, 0.2], [0.4, 0.9], [0.1, 0.9]]
        assert "reidEmbedding" not in data["results"][1]


async def test_recognize_person_and_wildlife(worker):
    worker.wildlife.classify = AsyncMock(return_value=WildlifeResult("hawk", 0.35, True, ("bird",)))
    await execute(
        worker,
        "recognizeKeyFrames",
        {
            "ramType": "video",
            "reqUrl": "/export",
            "resUrl": "/result",
            "camera": "cam",
            "event": "evt",
            "start": 1000,
            "end": 5000,
            "keyMoments": [3000],
            "thumbnailMeta": [
                {
                    "ts": 3000,
                    "roi": [
                        {"trackerId": i, "coord": [500 * i, 0, 400, 400], "objectType": kind}
                        for i, kind in enumerate(("person", "animal"))
                    ],
                }
            ],
        },
    )
    worker.wildlife.classify.assert_awaited_once_with(VECTOR)
    assert "hawk (predator)" in worker.vision.describe.await_args.kwargs["hint"]
    payload = worker._post_ram_callback.await_args.args[1]
    person, animal = payload["thumbnailTags"]
    assert person["reidEmbed"] == [50.0] + [0.0] * 1023
    assert "reidEmbed" not in animal
    assert "bird" in {t["tag"] for t in animal["tags"]}
    assert "bird" not in {t["tag"] for t in person["tags"]}
    assert "bird" in {t["tag"] for t in payload["keyMomentsTags"][0]["tags"]}
    assert "hawk" in payload["description"]
    assert worker.recent_activity[0]["wildlife"] == [{"species": "hawk", "isPredator": True}]


async def test_empty_detection_posts_empty_results(worker):
    worker.detector = SimpleNamespace(detect=AsyncMock(return_value=[]))
    await execute(
        worker,
        "RequestAI",
        {
            "targetUri": ":7445/segment-url",
            "resUrl": "/segments",
            "payload": {"imageUrl": "/image"},
        },
    )
    worker.embedder.embed_image_crops.assert_not_awaited()
    assert worker._post_json_callback.await_args.args[1] == {"results": []}


@pytest.mark.parametrize("use_roi", [True, False])
async def test_animal_without_indexed_animal_thumbnail(worker, use_roi):
    worker.wildlife.classify = AsyncMock(return_value=WildlifeResult("deer", 0.4, False, ("deer",)))
    worker.vision.enabled = False
    body = {
        "ramType": "video",
        "reqUrl": "/export",
        "camera": "cam",
        "event": "evt",
        "start": 1000,
        "end": 5000,
        "keyMoments": [3000],
        "smartDetectTypes": ["animal"],
        "thumbnailMeta": [
            {"ts": 3000, "roi": {"objectType": "person", "trackerId": 1, "coord": [0, 0, 400, 400]}}
        ],
    }
    if use_roi:
        body["roiMeta"] = [
            {
                "ts": 3200,
                "roi": {"objectType": "animal", "trackerId": 2, "coord": [600, 0, 400, 400]},
            }
        ]
    await execute(worker, "recognizeKeyFrames", body)
    worker.wildlife.classify.assert_awaited_once_with(VECTOR)
    payload = worker._post_ram_callback.await_args.args[1]
    assert "deer" in payload["description"]
    assert "deer" not in {t["tag"] for t in payload["thumbnailTags"][0]["tags"]}
    assert worker.recent_activity[0]["wildlife"] == [{"species": "deer", "isPredator": False}]
