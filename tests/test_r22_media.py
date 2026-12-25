"""Real local FFmpeg media checks; no camera or Protect connections."""
import asyncio
import io
import shutil
import subprocess
import time

import pytest
from aiohttp.test_utils import TestClient, TestServer
from PIL import Image

from keystone.aiport import build_analyzer_ffmpeg_args
from keystone.aiport_detector import SnapshotRingBuffer
from keystone.aiport_flv import FlvStreamRelay, build_flv_tag
from keystone.hd_snapshot import HdSnapshots
from keystone.live_preview import LivePreviews
from keystone.protect_overlay import ProtectOverlayRelay
from keystone.web_ui import create_status_app

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg unavailable")


def media_relay():
    video = subprocess.run([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=5",
        "-t", "3", "-c:v", "libx264", "-threads", "1", "-g", "5", "-bf", "0",
        "-pix_fmt", "yuv420p", "-f", "flv", "pipe:1",
    ], check=True, capture_output=True).stdout
    relay = FlvStreamRelay(ffmpeg_path="ffmpeg", device_id="test", rtsp_url="")
    relay.retain_previous_gop = True
    pos = 13
    while pos + 15 <= len(video):
        size = int.from_bytes(video[pos + 1:pos + 4], "big")
        ts = int.from_bytes(video[pos + 4:pos + 7], "big") | video[pos + 7] << 24
        body = video[pos + 11:pos + 11 + size]
        if video[pos] == 9 and body[1] == 0:
            relay._avc_sequence = body
        elif video[pos] == 9 and body[1] == 1:
            if body[0] == 0x17:
                if relay._gop:
                    relay._previous_gop = (relay._gop, relay._gop_anchors)
                relay._gop, relay._gop_anchors = [], []
            relay._gop.append((ts, build_flv_tag(9, body, ts)))
            relay._gop_anchors.append((ts, 1000000 + ts))
        pos += size + 15
    return relay


@pytest.mark.asyncio
async def test_real_gop_snapshot_and_fallback():
    relay = media_relay()
    assert relay.snapshot_gop_at(1000100, 10) is None
    matched = relay.snapshot_gop_at(1002200, 10)
    assert matched and matched[1:] == (200, 0)
    assert relay.snapshot_gop_at(1001200, 10) is not None  # previous GOP
    cache = SnapshotRingBuffer()
    cache.put("full.jpg", b"fallback")
    cache.put("crop.jpg", b"fallback")
    snapshots = HdSnapshots("ffmpeg")
    payload = {"smartDetectSnapshotFullFoV": "full.jpg", "smartDetectSnapshots": [
        {"clockBestWall": 1002200, "smartDetectSnapshot": "crop.jpg", "boundingBox": [100, 100, 400, 400]},
    ]}
    snapshots.request("test", relay, payload, cache, lambda: True, 10, True)
    await snapshots.tasks["test"]
    assert snapshots.stats["test"]["matched_estimated"] == 1
    assert Image.open(io.BytesIO(cache.get("full.jpg"))).size == (320, 180)
    assert Image.open(io.BytesIO(cache.get("full.jpg.original"))).size == (320, 180)
    assert Image.open(io.BytesIO(cache.get("crop.jpg"))).width > 0


def test_overlay_draws_only_on_separate_frame():
    relay = media_relay()
    overlay = ProtectOverlayRelay(ffmpeg_path="ffmpeg", device_id="test", source=relay,
                                  width=320, height=180, boxes=lambda _: [])
    frame = bytes(320 * 180 * 3)
    drawn = overlay._draw(frame, [(0.1, 0.1, 0.5, 0.5)])
    assert drawn != frame
    assert len(drawn) == len(frame)
    assert not relay.active_channels


@pytest.mark.asyncio
@pytest.mark.parametrize("fps", [5, 10])
async def test_real_overlay_extended_flv_loopback(monkeypatch, fps):
    source = media_relay()
    monkeypatch.setattr(source, "start", lambda: None)
    original = list(source._gop)
    received = bytearray()
    ready = asyncio.Event()

    async def sink(reader, writer):
        try:
            received.extend(await reader.readexactly(13))
            pictures = 0
            while True:
                header = await reader.readexactly(11)
                rest = await reader.readexactly(int.from_bytes(header[1:4], "big") + 20)
                received.extend(header + rest)
                if header[0] == 9 and rest[1] == 1:
                    pictures += 1
                    if pictures >= 8:
                        ready.set()
        except asyncio.IncompleteReadError:
            pass
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(sink, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    overlay = ProtectOverlayRelay(ffmpeg_path="ffmpeg", device_id="test", source=source,
                                  width=320, height=180, fps=fps, boxes=lambda _: [(0.1, 0.1, 0.5, 0.5)])
    assert overlay.fps == fps
    overlay.set_channel("video2", f"tcp://127.0.0.1:{port}", "boxed")
    overlay.start()
    try:
        async with asyncio.timeout(15):
            i = 0
            while not ready.is_set():
                _, wire = original[i % len(original)]
                size = int.from_bytes(wire[1:4], "big")
                ts = 3000 + i * 200
                tag = build_flv_tag(9, wire[11:11 + size], ts, extended=False)
                source._publish_local(9, tag, ts, wall_ms=int(time.time() * 1000))
                i += 1
                await asyncio.sleep(.2)
    finally:
        await overlay.stop()
        server.close()
        await server.wait_closed()
    assert not source._local_subscribers
    assert b"boxed" in received and len(received) > 100


@pytest.mark.asyncio
@pytest.mark.parametrize("fps", [5, 10])
async def test_real_preview_shares_decoder_and_releases_last_viewer(monkeypatch, fps):
    source = media_relay()
    monkeypatch.setattr(source, "start", lambda: None)
    original = list(source._gop)
    previews = LivePreviews()
    args = build_analyzer_ffmpeg_args(ffmpeg_path="ffmpeg", stream_url="", stdin_flv=True,
                                     detect_fps=fps, analyze_max_width=320)

    async def stream(request, authorize):
        return await previews.stream(request, "CAM", source, args, lambda: 1, lambda: True, authorize, fps)

    async def publish():
        i = 0
        while True:
            _, wire = original[i % len(original)]
            size = int.from_bytes(wire[1:4], "big")
            ts = 3000 + i * 200
            source._publish_local(9, build_flv_tag(9, wire[11:11 + size], ts, extended=False),
                                  ts, wall_ms=int(time.time() * 1000))
            i += 1
            await asyncio.sleep(.2)

    app = create_status_app(lambda: {}, list, live_preview=stream, management_password="fixture-dashboard-password",
                            management_trusted_proxies=["127.0.0.1/32"])
    producer = asyncio.create_task(publish())
    try:
        async with TestClient(TestServer(app)) as client:
            headers = {"X-Forwarded-Proto": "https", "Sec-Fetch-Site": "same-origin"}
            assert (await client.get("/api/live/CAM", headers=headers)).status == 401
            origin = f"https://{client.make_url('/').raw_authority}"
            login = await client.post("/api/management/session", json={"password": "fixture-dashboard-password"},
                                      headers={"Origin": origin, "X-Forwarded-Proto": "https"})
            cookies = {"keystone_management": login.cookies["keystone_management"].value}
            one = await client.get("/api/live/CAM", headers=headers, cookies=cookies)
            two = await client.get("/api/live/CAM", headers=headers, cookies=cookies)
            async with asyncio.timeout(15):
                for response in (one, two):
                    length = int.from_bytes(await response.content.readexactly(4), "big")
                    packet = await response.content.readexactly(length)
                    assert b"\xff\xd8" in packet
            assert len(source._local_subscribers) == 1
            status = previews.status("CAM", available=True)
            assert status["viewers"] == 2 and status["decoderRunning"] and not status["resourcesReleased"]
            one.close()
            two.close()
            async with asyncio.timeout(5):
                while previews.cameras:
                    await asyncio.sleep(.1)
            assert previews.status("CAM", available=True)["resourcesReleased"]
    finally:
        await previews.close("CAM")
        producer.cancel()
        await asyncio.gather(producer, return_exceptions=True)
    assert not source._local_subscribers
