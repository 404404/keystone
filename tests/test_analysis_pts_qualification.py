"""Source PTS checks must survive bounded-queue replacement."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from test_aiport import _analyzer_camera, _analyzer_stream_process, _make_jpeg

from keystone import aiport
from keystone.aiport_camera_clock import CameraClock
from keystone.aiport_detector import Detection
from keystone.aiport_pipeline import FairInferenceGate
from keystone.hd_snapshot import HdSnapshots
from keystone.plate_osd import OsdConfig, OsdWorker
from keystone.protect_overlay import ProtectOverlayRelay


@pytest.mark.parametrize(("stamps", "fault"), [
    ([17000 + round(i * 1000 / fps) for i in range(32)], None) for fps in (0.5, 1, 1.5, 2, 5)
] + [
    ([0, 1000, 2090, 2950, 4100], None),
    ([0, 1000, 1000, 3000], 3),
    ([0, 1000, -1000, 3000], 3),
    ([0, 1000, 30000, 31000], 3),
])
async def test_source_pts_validation_before_queue_replacement(stamps, fault):
    clock = CameraClock()
    clock.max_output_pts_gap_ms = 10000
    stream = asyncio.StreamReader()
    stream.feed_data(b"".join(f"keystone_frame {pts} 1/1000\n".encode() for pts in stamps))
    stream.feed_eof()
    await clock.read_stderr(stream, sequence_frames=True)
    clock.discard_frame_timestamps_before(len(stamps))
    assert await clock._frame_pts(len(stamps), 0.1) == stamps[-1]
    assert clock.output_discontinuous_at(len(stamps)) is (fault is not None)
    if fault:
        assert not clock.output_discontinuous_at(fault - 1)
        assert clock.output_discontinuous_at(fault)


def configure_profile_reader(tmp_path, monkeypatch):
    svc, cam = _analyzer_camera(tmp_path)
    svc.config.aiport.detect_fps = 1
    svc.config.aiport.snapshot_max_width = 0
    svc.config.aiport.motion_crops = 0
    cam.analysis_mode = "profile"
    cam.analysis_profile_token = "minor"
    cam.profile_catalog = [SimpleNamespace(rtsp_url="rtsp://localhost/minor",
                                           profile=SimpleNamespace(token="minor", width=640, height=360),
                                           observed={"width": 640, "height": 360}, matches_paired_stream=False)]
    monkeypatch.setattr(svc, "_resolve_media_route", lambda _: SimpleNamespace(
        analysis_url="rtsp://localhost/minor", wait_reason=None))
    monkeypatch.setattr(svc, "_local_analysis_flv_relay", lambda _: None)
    monkeypatch.setattr(aiport, "validate_profile_rtsp_url", lambda _: None)
    monkeypatch.setattr(aiport, "verify_profile_media_tools", lambda *a, **kw: None)
    monkeypatch.setattr(aiport, "resolve_ffprobe", lambda _: "ffprobe")
    monkeypatch.setattr(svc, "_analyzer_hwaccel", AsyncMock(return_value=(None, None)))
    return svc, cam


@pytest.mark.parametrize("blocked_frames", [13, 30])
async def test_slow_consumer_preserves_event_and_reader(tmp_path, monkeypatch, blocked_frames):
    svc, cam = configure_profile_reader(tmp_path, monkeypatch)
    monkeypatch.setattr(aiport, "MotionGate", lambda **kw: SimpleNamespace(
        has_motion=lambda frame: True, scene_transition=False,
        box_has_motion=lambda *a: True, box_has_foreground=lambda *a: True))
    cam.tracker.stationary_timeout_ms = cam.tracker.stationary_expire_ms = 60_000
    cam.tracker.leave_grace_ms = 60_000
    entered, busy, release = (asyncio.Event() for _ in range(3))
    calls = []
    person = Detection("person", .95, (100, 200, 200, 600), (.1, .2, .3, .8))

    async def detect(*args, **kwargs):
        calls.append(None)
        if len(calls) == 1:
            return []
        if len(calls) == 3:
            busy.set()
            await release.wait()
        return [person]

    async def emit(_cam, event):
        if event["edgeType"] == "enter":
            entered.set()

    monkeypatch.setattr(svc, "_detect_objects", detect)
    sent = AsyncMock(side_effect=emit)
    monkeypatch.setattr(svc, "_emit_smart_event", sent)
    update = Mock(wraps=cam.tracker.update)
    monkeypatch.setattr(cam.tracker, "update", update)
    proc = _analyzer_stream_process()
    proc.stderr = asyncio.StreamReader()
    launch = AsyncMock(return_value=proc)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    monkeypatch.setattr(aiport, "terminate_process", AsyncMock(side_effect=lambda _: svc._cameras.clear()))

    def feed(index):
        proc.stderr.feed_data(f"keystone_frame {index * 1000} 1/1000\n".encode())
        proc.stdout.feed_data(_make_jpeg((index % 256, 0, 0)))

    task = asyncio.create_task(svc._analyze_camera_loop(cam))
    try:
        async with asyncio.timeout(blocked_frames + 20):
            feed(0)
            await asyncio.sleep(0.05)
            feed(1)
            await entered.wait()
            feed(2)
            await busy.wait()
            for index in range(3, blocked_frames + 3):
                feed(index)
                # Keep the source at 1 FPS while inference is blocked in real time.
                await asyncio.sleep(1)
            proc.stderr.feed_eof()
            proc.stdout.feed_eof()
            release.set()
            await task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert launch.await_count == 1
    assert cam.frames_dropped > 0
    assert [c.args[1]["edgeType"] for c in sent.await_args_list if c.args[1]["edgeType"] != "moving"] == ["enter"]
    epochs = [c.kwargs["clock_epoch"] for c in update.call_args_list]
    assert len(epochs) >= 2 and all(epoch is epochs[0] for epoch in epochs)


@pytest.mark.parametrize("bad_pts", [1000, -1000, 30000, None])
async def test_profile_reader_stops_for_real_pts_fault(tmp_path, monkeypatch, bad_pts):
    svc, cam = configure_profile_reader(tmp_path, monkeypatch)
    proc = _analyzer_stream_process()
    proc.stderr = asyncio.StreamReader()
    launch = AsyncMock(return_value=proc)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    monkeypatch.setattr(aiport, "terminate_process", AsyncMock(side_effect=lambda _: svc._cameras.clear()))
    monkeypatch.setattr(svc, "_detect_objects", AsyncMock(return_value=[]))
    task = asyncio.create_task(svc._analyze_camera_loop(cam))
    try:
        async with asyncio.timeout(5):
            for pts in (0, 1000, bad_pts):
                if pts is not None:
                    proc.stderr.feed_data(f"keystone_frame {pts} 1/1000\n".encode())
                else:
                    proc.stderr.feed_eof()
                proc.stdout.feed_data(_make_jpeg())
                await asyncio.sleep(0.02)
            proc.stderr.feed_eof()
            await task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert launch.await_count == 1
    assert cam.analysis_reader_last_exit_initiator == (
        "analysis_source_pts_unavailable" if bad_pts is None else "analysis_source_pts_discontinuity"
    )


async def test_optional_work_and_inference_contention_do_not_share_a_slot(monkeypatch):
    model_started, decode_started, ocr_started, overlay_blocked, release = (asyncio.Event() for _ in range(5))

    class Decoder:
        returncode = None

        async def communicate(self, _):
            decode_started.set()
            await asyncio.Event().wait()

        def terminate(self):
            self.returncode = -15

        async def wait(self):
            return self.returncode

    class Ocr:
        async def read(self, *_):
            ocr_started.set()
            await asyncio.Event().wait()

    decoder = Decoder()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=decoder))
    snapshots, ocr, gate = HdSnapshots("ffmpeg"), OsdWorker(Ocr()), FairInferenceGate(1)
    relay = SimpleNamespace(snapshot_gop_at=lambda *_: (b"synthetic-gop", 0, 0))
    cfg = OsdConfig(enabled=True, regions=((0, 0, 1, 1),), initial_delay=0,
                    max_samples=1, confirmation_count=1, timeout=0.5)

    async def slow_model():
        model_started.set()
        await release.wait()

    async def image():
        return b"synthetic-image"

    overlay = SimpleNamespace(width=2, height=2, fps=5, active_channels={"video2": True},
                              boxes=lambda _: [], _draw=lambda frame, _: frame)
    local = SimpleNamespace(closed=False, frame_timing=lambda *_: (0, 0), frame_wall_ms=lambda _: 0)
    pixels = asyncio.StreamReader()
    pixels.feed_data(bytes(12))

    async def drain():
        overlay_blocked.set()
        await release.wait()
        overlay.active_channels.clear()

    writer = SimpleNamespace(write=Mock(), drain=drain)
    snapshots.request("CAM-A", relay, {"smartDetectSnapshotFullFoV": "full.jpg",
                                      "smartDetectSnapshots": [{"clockBestWall": 1, "boundingBox": [0, 0, 500, 500]}]},
                      {}, lambda: True, 150)
    ocr.trigger("CAM-A", cfg, image, lambda: True)
    first = asyncio.create_task(gate.run("CAM-A", slow_model))
    draw = asyncio.create_task(ProtectOverlayRelay._draw_frames(overlay, local, pixels, writer))
    try:
        await asyncio.wait_for(asyncio.gather(model_started.wait(), decode_started.wait(),
                                             ocr_started.wait(), overlay_blocked.wait()), 3)
        second = asyncio.create_task(gate.run("CAM-B", lambda: asyncio.sleep(0, result="ok")))
        await snapshots.stop("CAM-A")
        await ocr.tasks["CAM-A"]
        assert decoder.returncode == -15 and ocr.stats["CAM-A"]["timeout"] == 1
        assert gate.active == 1 and not second.done()
        release.set()
        await first
        assert await second == "ok"
        await draw
        await gate.drain()
        assert gate.peak_active == 1 and not snapshots.tasks
    finally:
        release.set()
        await asyncio.gather(first, draw, return_exceptions=True)
        await snapshots.stop("CAM-A")
        await ocr.stop("CAM-A")
