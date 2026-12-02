"""AI Port speech detection: Silero VAD, SpeechEventTracker and EventSmartAudio wiring."""

from __future__ import annotations

import asyncio
import hashlib
import os
import sys
from pathlib import Path
from typing import Any

import numpy as np
import pytest

import keystone.aiport as aiport_mod
import keystone.aiport_audio as audio_mod
from keystone.aiport import AiPortService, PairedCameraState
from keystone.aiport_audio import (
    ALL_PROTECT_AUDIO_TYPES,
    CONTEXT_SAMPLES,
    FRAME_MS,
    SILERO_VAD_SHA256,
    WINDOW_SAMPLES,
    SileroVadDetector,
    SileroVadStreamState,
    SpeechEventTracker,
    build_smart_audio_payload,
    dbfs_to_level,
    ensure_silero_vad_model,
    pcm_s16le_to_float32,
    rms_to_dbfs,
)
from keystone.aiport_detector import Detection
from keystone.brand import env_var
from keystone.config import Config, load_config

CAM = "AABBCCDDEEFF"
PROTECT_AUDIO_TYPES = {
    "alrmSmoke",
    "alrmCmonx",
    "alrmSiren",
    "alrmBabyCry",
    "alrmSpeak",
    "alrmBark",
    "alrmBurglar",
    "alrmCarHorn",
    "alrmGlassBreak",
}
REQUIRED_KEYS = {
    "deviceID",
    "clockMonotonic",
    "clockStream",
    "clockStreamRate",
    "clockWall",
    "eventId",
    "leveldB",
    "levels",
    "loudNoise",
    "soundLoss",
} | PROTECT_AUDIO_TYPES


def _assert_protect_payload(p: dict[str, Any], edge: str) -> None:
    """Mirror Protect 7.3.74 audioMessageAjvParseRaw + onAudioAlarm expectations."""
    assert REQUIRED_KEYS <= set(p)
    assert p["deviceID"] == CAM
    for key in ("clockMonotonic", "clockStream", "clockWall", "eventId", "levels"):
        assert isinstance(p[key], int) and not isinstance(p[key], bool), key
    assert p["clockStreamRate"] == 1000
    assert isinstance(p["leveldB"], float) and -90.0 <= p["leveldB"] <= 0.0
    assert 0 <= p["levels"] <= 100
    assert p["loudNoise"] == "none" and p["soundLoss"] == "none"
    assert p["alrmSpeak"] == edge
    assert all(p[k] == "none" for k in PROTECT_AUDIO_TYPES - {"alrmSpeak"})
    if edge == "leave":
        # onAudioAlarm: Object.values(AUDIO_TYPES).every(e => f[e] && ["leave","none"].includes(f[e]))
        assert all(p[k] in {"leave", "none"} for k in PROTECT_AUDIO_TYPES)


# --------------------------------------------------------------------------------------------
# Wire schema
# --------------------------------------------------------------------------------------------


def test_build_smart_audio_payload_matches_protect_schema():
    assert set(ALL_PROTECT_AUDIO_TYPES) == PROTECT_AUDIO_TYPES
    for edge in ("enter", "moving", "leave"):
        p = build_smart_audio_payload(
            device_id="aabbccddeeff",
            edge=edge,
            event_id=7,
            clock_wall=1_700_000_000_123,
            clock_stream=45_000,
            clock_monotonic=999,
            level_db=-23.456,
        )
        _assert_protect_payload(p, edge)
        assert p["eventId"] == 7
        assert p["leveldB"] == -23.46
    # Level clamping and explicit levels override
    loud = build_smart_audio_payload(
        device_id=CAM, edge="enter", event_id=1, clock_wall=1, clock_stream=1,
        clock_monotonic=1, level_db=12.0, levels=250,
    )
    assert loud["leveldB"] == 0.0 and loud["levels"] == 100
    with pytest.raises(ValueError):
        build_smart_audio_payload(
            device_id=CAM, edge="start", event_id=1, clock_wall=1, clock_stream=1,
            clock_monotonic=1, level_db=-20,
        )


def test_level_helpers():
    assert rms_to_dbfs(0.0) == -90.0
    assert rms_to_dbfs(float("nan")) == -90.0
    assert rms_to_dbfs(1.0) == 0.0
    assert rms_to_dbfs(0.1) == pytest.approx(-20.0)
    assert dbfs_to_level(-90.0) == 0 and dbfs_to_level(0.0) == 100 and dbfs_to_level(-45.0) == 50
    pcm = np.array([0, 16384, -32768, 32767], dtype="<i2").tobytes() + b"\x01"
    floats = pcm_s16le_to_float32(pcm)
    assert floats.dtype == np.float32 and floats.shape == (4,)
    assert floats[1] == 0.5 and floats[2] == -1.0


# --------------------------------------------------------------------------------------------
# SpeechEventTracker
# --------------------------------------------------------------------------------------------


class _Feeder:
    def __init__(self, tracker: SpeechEventTracker, start_ms: int = 10_000) -> None:
        self.tracker = tracker
        self.t = start_ms

    def feed(self, prob: float, duration_ms: int, rms: float = 0.1) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        for _ in range(max(1, duration_ms // FRAME_MS)):
            self.t += FRAME_MS
            events += self.tracker.update(
                prob, rms, wall_ms=1_000_000 + self.t, stream_ms=self.t, mono_ms=self.t
            )
        return events


def _tracker(**kw: Any) -> SpeechEventTracker:
    return SpeechEventTracker(CAM, **kw)


def test_tracker_ignores_short_noise():
    f = _Feeder(_tracker())
    assert f.feed(0.9, 400) == []  # < 600 ms
    assert f.feed(0.05, 3000) == []
    assert not f.tracker.active and f.tracker.event_id == 0


def test_tracker_enter_moving_leave_lifecycle():
    f = _Feeder(_tracker(heartbeat_interval_ms=5_000))
    events = f.feed(0.9, 700)
    assert [e["alrmSpeak"] for e in events] == ["enter"]
    enter = events[0]
    _assert_protect_payload(enter, "enter")
    # Enter is backdated by min_speech_ms so Protect's window covers the utterance start
    # 19 frames x 32 ms = 608 ms >= min_speech_ms -> enter at t=10608, backdated by 600 ms
    enter_at = 10_000 + 19 * FRAME_MS
    assert enter["clockMonotonic"] == enter_at - 600
    assert enter["clockStream"] == enter_at - 600
    assert enter["clockWall"] == 1_000_000 + enter_at - 600
    assert enter["eventId"] == 1

    events = f.feed(0.9, 11_000)
    assert [e["alrmSpeak"] for e in events] == ["moving", "moving"]
    for e in events:
        _assert_protect_payload(e, "moving")
        assert e["eventId"] == 1

    events = f.feed(0.02, 1_500)
    assert events == []  # still within hangover
    events = f.feed(0.02, 1_000)
    assert [e["alrmSpeak"] for e in events] == ["leave"]
    _assert_protect_payload(events[0], "leave")
    assert events[0]["eventId"] == 1
    assert not f.tracker.active


def test_tracker_short_pause_bridges_single_event():
    f = _Feeder(_tracker())
    assert [e["alrmSpeak"] for e in f.feed(0.9, 800)] == ["enter"]
    assert f.feed(0.1, 1_200) == []  # pause < hangover
    assert f.feed(0.9, 2_000) == []  # same event continues
    # Hysteresis: probability above threshold-0.15 keeps it alive
    assert f.feed(0.45, 3_000) == []
    leave = f.feed(0.0, 2_100)
    assert [e["alrmSpeak"] for e in leave] == ["leave"] and leave[0]["eventId"] == 1
    assert f.tracker.events_started == 1


def test_tracker_max_event_and_cooldown():
    f = _Feeder(_tracker(max_event_seconds=5.0, cooldown_ms=1_000, heartbeat_interval_ms=60_000))
    events = f.feed(0.95, 6_000)
    assert [e["alrmSpeak"] for e in events] == ["enter", "leave"]
    assert events[1]["eventId"] == 1
    # Within cooldown, continued speech cannot start a new event
    assert f.feed(0.95, 900) == []
    # After cooldown, sustained speech starts event 2
    events = f.feed(0.95, 800)
    assert [e["alrmSpeak"] for e in events] == ["enter"]
    assert events[0]["eventId"] == 2


def test_tracker_flush_leave_only_when_active():
    tracker = _tracker()
    assert tracker.flush_leave(1, 1, 1) is None
    f = _Feeder(tracker)
    f.feed(0.9, 700)
    assert tracker.active
    leave = tracker.flush_leave(2_000_000, 50_000, f.t)
    assert leave is not None
    _assert_protect_payload(leave, "leave")
    assert leave["clockWall"] == 2_000_000
    assert not tracker.active
    assert tracker.flush_leave(1, 1, 1) is None


# --------------------------------------------------------------------------------------------
# SileroVadDetector
# --------------------------------------------------------------------------------------------


class _Input:
    def __init__(self, name: str) -> None:
        self.name = name


class _FakeSession:
    """Echoes state+1 and records inputs to verify context/state propagation."""

    def __init__(self) -> None:
        self.calls: list[dict[str, np.ndarray]] = []

    def get_inputs(self) -> list[_Input]:
        return [_Input("input"), _Input("state"), _Input("sr")]

    def run(self, _outputs: Any, feeds: dict[str, np.ndarray]) -> list[np.ndarray]:
        self.calls.append({k: np.array(v, copy=True) for k, v in feeds.items()})
        prob = float(np.abs(feeds["input"][0, CONTEXT_SAMPLES:]).mean() > 0.1)
        return [np.array([[prob]], dtype=np.float32), feeds["state"] + 1.0]


def _write_model(dir_: Path, data: bytes = b"fake-onnx-model") -> str:
    dir_.mkdir(parents=True, exist_ok=True)
    (dir_ / "silero_vad.onnx").write_bytes(data)
    return hashlib.sha256(data).hexdigest()


def test_ensure_model_sha256_verification_and_atomic_download(tmp_path: Path, monkeypatch):
    good = b"good-model-bytes"
    good_sha = hashlib.sha256(good).hexdigest()
    model_dir = tmp_path / "vad"

    # Corrupted cached file + no auto-download -> deleted and refused
    _write_model(model_dir, b"corrupted")
    with pytest.raises(FileNotFoundError):
        ensure_silero_vad_model(model_dir, auto_download=False, sha256=good_sha)
    assert not (model_dir / "silero_vad.onnx").exists()

    # Download that yields the wrong bytes -> RuntimeError, nothing left behind
    def bad_download(_url: str, dest: Path) -> None:
        dest.write_bytes(b"tampered")

    monkeypatch.setattr(audio_mod, "_download", bad_download)
    with pytest.raises(RuntimeError, match="SHA-256 mismatch"):
        ensure_silero_vad_model(model_dir, auto_download=True, sha256=good_sha)
    assert sorted(p.name for p in model_dir.iterdir()) == []

    # Good download lands atomically via .part -> rename
    seen: list[Path] = []

    def good_download(url: str, dest: Path) -> None:
        assert url == audio_mod.SILERO_VAD_URL
        assert dest.name.endswith(".part")
        seen.append(dest)
        dest.write_bytes(good)

    monkeypatch.setattr(audio_mod, "_download", good_download)
    path = ensure_silero_vad_model(model_dir, auto_download=True, sha256=good_sha)
    assert path.read_bytes() == good and seen and not seen[0].exists()
    # Cached + verified: no re-download
    monkeypatch.setattr(audio_mod, "_download", bad_download)
    assert ensure_silero_vad_model(model_dir, auto_download=True, sha256=good_sha) == path


def test_pinned_model_constants():
    assert len(audio_mod.SILERO_VAD_COMMIT) == 40
    assert audio_mod.SILERO_VAD_COMMIT in audio_mod.SILERO_VAD_URL
    assert audio_mod.SILERO_VAD_URL.startswith("https://raw.githubusercontent.com/snakers4/silero-vad/")
    assert len(SILERO_VAD_SHA256) == 64


async def test_detector_rejects_mismatched_model_and_is_lazy(tmp_path: Path):
    model_dir = tmp_path / "vad"
    _write_model(model_dir, b"wrong")
    created: list[Path] = []
    det = SileroVadDetector(
        model_dir=model_dir,
        auto_download=False,
        sha256="0" * 64,
        session_factory=lambda p: created.append(p) or _FakeSession(),
    )
    assert not det.ready
    with pytest.raises(FileNotFoundError):
        await det.prepare()
    assert created == [] and det.last_error


async def test_detector_state_and_context_propagation(tmp_path: Path):
    model_dir = tmp_path / "vad"
    sha = _write_model(model_dir)
    session = _FakeSession()
    det = SileroVadDetector(
        model_dir=model_dir, auto_download=False, sha256=sha, session_factory=lambda _p: session
    )
    await det.prepare()
    await det.prepare()  # idempotent
    assert det.ready

    stream_a = SileroVadStreamState()
    stream_b = SileroVadStreamState()
    loud = np.full(WINDOW_SAMPLES * 2 + 100, 0.5, dtype=np.float32)
    probs, rms = await det.process(stream_a, loud)
    assert probs.tolist() == [1.0, 1.0]
    assert rms.shape == (2,) and rms[0] == pytest.approx(0.5)
    assert len(stream_a.pending) == 100
    # Every call is [1, 576] float32 + [2,1,128] state + int64 sr scalar
    for call in session.calls:
        assert call["input"].shape == (1, WINDOW_SAMPLES + CONTEXT_SAMPLES)
        assert call["input"].dtype == np.float32
        assert call["state"].shape == (2, 1, 128)
        assert call["sr"].dtype == np.int64 and int(call["sr"]) == 16000
    # Context carried: second frame's prefix == last 64 samples of first frame
    assert np.allclose(session.calls[1]["input"][0, :CONTEXT_SAMPLES], 0.5)
    assert np.all(session.calls[0]["input"][0, :CONTEXT_SAMPLES] == 0.0)
    assert float(stream_a.state.mean()) == 2.0  # two runs -> state+1 twice

    # Independent per-camera streams share the session but not RNN state
    quiet = np.zeros(WINDOW_SAMPLES, dtype=np.float32)
    probs_b, _ = await det.process(stream_b, quiet)
    assert probs_b.tolist() == [0.0]
    assert float(stream_b.state.mean()) == 1.0 and float(stream_a.state.mean()) == 2.0
    # Leftover samples complete a frame on the next call
    probs, _ = await det.process(stream_a, np.full(WINDOW_SAMPLES - 100, 0.5, dtype=np.float32))
    assert len(probs) == 1 and len(stream_a.pending) == 0
    assert det.frames_inferred == 4


def _real_model_dir() -> Path | None:
    raw = os.environ.get("KEYSTONE_TEST_SILERO_VAD_DIR", "")
    if not raw:
        return None
    path = Path(raw) / "silero_vad.onnx"
    if not path.is_file() or audio_mod._sha256_file(path) != SILERO_VAD_SHA256:
        return None
    return Path(raw)


@pytest.mark.skipif(_real_model_dir() is None, reason="set KEYSTONE_TEST_SILERO_VAD_DIR to a verified model")
async def test_real_silero_model_contract():
    det = SileroVadDetector(model_dir=_real_model_dir(), auto_download=False)  # type: ignore[arg-type]
    await det.prepare()
    stream = SileroVadStreamState()
    probs, _ = await det.process(stream, np.zeros(16_000, dtype=np.float32))
    assert len(probs) == 31 and float(probs.max()) < 0.1
    sr = 16_000
    t = np.arange(sr * 2) / sr
    f0 = 140 + 20 * np.sin(2 * np.pi * 0.7 * t)
    phase = 2 * np.pi * np.cumsum(f0) / sr
    voiced = sum(np.sin(k * phase) / k for k in range(1, 15))
    voiced = voiced * (0.5 + 0.5 * np.sin(2 * np.pi * 4 * t)) ** 2
    voiced = (0.3 * voiced / np.abs(voiced).max()).astype(np.float32)
    probs, _ = await det.process(stream, voiced)
    assert probs.dtype == np.float32 and np.all((probs >= 0) & (probs <= 1))


# --------------------------------------------------------------------------------------------
# AiPortService integration
# --------------------------------------------------------------------------------------------


class _FakeDetector:
    async def prepare(self) -> None:
        return None

    async def detect(self, image_bytes: bytes) -> list[Detection]:
        return []


class _FakeVad:
    """Amplitude-gated stand-in for Silero (prob 1.0 when a 32 ms frame is loud)."""

    def __init__(self) -> None:
        self.prepared = 0

    async def prepare(self) -> None:
        self.prepared += 1

    async def process(self, stream: SileroVadStreamState, samples: np.ndarray):
        buf = np.concatenate([stream.pending, samples])
        n = len(buf) // WINDOW_SAMPLES
        stream.pending = buf[n * WINDOW_SAMPLES :]
        frames = buf[: n * WINDOW_SAMPLES].reshape(n, WINDOW_SAMPLES)
        rms = np.sqrt(np.mean(frames**2, axis=1)).astype(np.float32)
        return (rms > 0.05).astype(np.float32), rms

    def status(self) -> dict[str, Any]:
        return {"ready": self.prepared > 0}


FAKE_FFMPEG = """
import sys, time, struct, math
url = sys.argv[sys.argv.index("-i") + 1]
out = sys.stdout.buffer
def write(seconds, amp):
    n = int(16000 * seconds)
    out.write(struct.pack("<%dh" % n, *[int(amp * 32767 * math.sin(i * 0.2)) for i in range(n)]))
    out.flush()
if "silent" in url:
    time.sleep(60)
elif "speech-hold" in url:
    write(0.3, 0.0); write(1.5, 0.6)
    while True:
        write(0.25, 0.6); time.sleep(0.05)
elif "speech-eof" in url:
    write(0.3, 0.0); write(1.2, 0.6); write(0.1, 0.0)
"""


def _service(tmp_path: Path, *, vad_enabled: bool = True, fake_vad: Any = None) -> AiPortService:
    cfg = Config(state_dir=tmp_path / "state")
    cfg.aiport.enabled = True
    cfg.aiport.audio_vad_enabled = vad_enabled
    script = tmp_path / "fake_ffmpeg.py"
    script.write_text(f"#!{sys.executable}\n{FAKE_FFMPEG}")
    script.chmod(0o755)
    cfg.ffmpeg_path = str(script)
    cfg.resolve_defaults()
    return AiPortService(
        cfg,
        expected_fingerprint="0" * 64,
        detector=_FakeDetector(),  # type: ignore[arg-type]
        audio_vad=fake_vad or _FakeVad(),  # type: ignore[arg-type]
    )


def _capture(svc: AiPortService) -> list[tuple[str, dict[str, Any]]]:
    sent: list[tuple[str, dict[str, Any]]] = []

    async def fake_send(fn: str, payload: dict[str, Any] | None = None, **_kw: Any) -> int:
        sent.append((fn, dict(payload or {})))
        return len(sent)

    svc._send_msg = fake_send  # type: ignore[method-assign]
    return sent


def _audio(sent: list[tuple[str, dict[str, Any]]]) -> list[dict[str, Any]]:
    return [p for fn, p in sent if fn == "EventSmartAudio"]


async def _wait_for(pred, timeout: float = 5.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not pred():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.02)


def _settings(speak: Any) -> dict[str, Any]:
    payload = {
        f"enableAlrm{k}": 0
        for k in ("Smoke", "Cmonx", "Siren", "BabyCry", "Bark", "Burglar", "CarHorn", "GlassBreak")
    }
    payload.update(
        enableAlrmSpeak=speak, recordEventSpeak=0, recordEventSmoke=0, recordEventCmonx=0,
        sendPulse=0, deviceID=CAM,
    )
    return payload


def test_features_payload_advertises_alrm_speak(tmp_path: Path):
    svc = _service(tmp_path)
    on = svc._features_payload(has_audio=True)
    assert "alrmSpeak" in on["smartDetect"] and on["mic"] is True
    assert {"person", "vehicle", "animal", "lineCrossing", "lineCrossingCounting"} <= set(on["smartDetect"])
    off = svc._features_payload(has_audio=False)
    assert "alrmSpeak" not in off["smartDetect"] and off["mic"] is False

    svc2 = _service(tmp_path, vad_enabled=False)
    disabled = svc2._features_payload(has_audio=True)
    assert "alrmSpeak" not in disabled["smartDetect"] and disabled["mic"] is True


@pytest.mark.parametrize(("audio", "enabled", "expected"), [(True, True, True), (False, True, False), (True, False, False)])
async def test_aiport_status_is_audio_event_ready(tmp_path: Path, monkeypatch, audio, enabled, expected):
    svc = _service(tmp_path, vad_enabled=enabled)
    sent = _capture(svc)
    svc._cameras[CAM] = PairedCameraState(device_id=CAM, stream_url="rtsp://x", audio=audio)
    real_sleep = asyncio.sleep
    monkeypatch.setattr(aiport_mod.asyncio, "sleep", lambda _s: real_sleep(0))
    svc.connected = True
    await svc._emit_camera_ready(CAM)
    status = [p for fn, p in sent if fn == "EventAIPortStatus"]
    assert status and status[0]["isAudioEventReady"] is expected
    flags = [p for fn, p in sent if fn == "EventFeatureFlagsUpdated"]
    assert flags and ("alrmSpeak" in flags[0]["smartDetect"]) is expected


async def test_change_audio_events_settings_starts_and_stops_vad(tmp_path: Path):
    svc = _service(tmp_path)
    sent = _capture(svc)
    started: list[str] = []
    gate = asyncio.Event()

    async def fake_loop(cam: PairedCameraState) -> None:
        started.append(cam.device_id)
        await gate.wait()

    svc._audio_vad_camera_loop = fake_loop  # type: ignore[method-assign]
    cam = PairedCameraState(device_id=CAM, stream_url="rtsp://x", audio=True)
    svc._cameras[CAM] = cam

    # enableAlrmSpeak=0: nothing runs (zero ffmpeg / zero model load)
    reply = await svc._dispatch_rpc("ChangeAudioEventsSettings", _settings(0))
    assert reply["deviceID"] == CAM and cam.audio_vad_task is None and started == []

    for truthy in (1, True, "1"):
        reply = await svc._dispatch_rpc("ChangeAudioEventsSettings", _settings(truthy))
        assert reply == _settings(truthy)
        await asyncio.sleep(0)
        assert cam.audio_speak_enabled and cam.audio_vad_task is not None
    assert started == [CAM]  # not restarted while running
    assert svc.status()["pairedCameras"][0]["audioVadRunning"] is True

    # Open speech event, then Protect disables speech -> task stopped + leave flushed
    tracker = cam.audio_tracker
    assert tracker is not None
    _Feeder(tracker).feed(0.9, 700)
    assert tracker.active
    await svc._dispatch_rpc("ChangeAudioEventsSettings", _settings(None))
    assert cam.audio_vad_task is None and not cam.audio_speak_enabled
    leaves = _audio(sent)
    assert len(leaves) == 1
    _assert_protect_payload(leaves[0], "leave")
    status = svc.status()
    assert status["totalAudioEvents"] == 1 and status["audioVadEnabled"] is True
    assert status["pairedCameras"][0]["audioEventsEmitted"] == 1

    # Camera without audio, or audio_vad disabled: never starts
    cam.audio = False
    await svc._dispatch_rpc("ChangeAudioEventsSettings", _settings(1))
    assert cam.audio_vad_task is None
    cam.audio = True
    svc.config.aiport.audio_vad_enabled = False
    await svc._dispatch_rpc("ChangeAudioEventsSettings", _settings(1))
    assert cam.audio_vad_task is None
    # Unknown camera is acknowledged without side effects
    other = {**_settings(1), "deviceID": "112233445566"}
    assert await svc._dispatch_rpc("ChangeAudioEventsSettings", other) == other
    gate.set()


async def test_real_loop_emits_enter_and_flushes_leave_on_eof(tmp_path: Path):
    vad = _FakeVad()
    svc = _service(tmp_path, fake_vad=vad)
    sent = _capture(svc)
    cam = PairedCameraState(device_id=CAM, stream_url="rtsp://cam/speech-eof", audio=True)
    svc._cameras[CAM] = cam
    await svc._dispatch_rpc("ChangeAudioEventsSettings", _settings(1))
    await _wait_for(lambda: len(_audio(sent)) >= 2)
    events = _audio(sent)
    assert [e["alrmSpeak"] for e in events[:2]] == ["enter", "leave"]
    _assert_protect_payload(events[0], "enter")
    _assert_protect_payload(events[1], "leave")
    assert events[0]["eventId"] == events[1]["eventId"] == 1
    assert events[0]["clockWall"] <= events[1]["clockWall"]
    assert vad.prepared >= 1
    await svc._stop_camera_pipelines(cam)
    assert cam.audio_vad_task is None


async def test_unpair_reset_and_url_change_stop_vad_and_flush(tmp_path: Path, monkeypatch):
    svc = _service(tmp_path)
    sent = _capture(svc)

    async def no_ready(_dev_id: str) -> None:
        return None

    svc._emit_camera_ready = no_ready  # type: ignore[method-assign]
    started_urls: list[str] = []
    real_loop = svc._audio_vad_camera_loop

    async def tracking_loop(cam: PairedCameraState) -> None:
        started_urls.append(cam.stream_url)
        await real_loop(cam)

    svc._audio_vad_camera_loop = tracking_loop  # type: ignore[method-assign]
    # Keep the video analyzer out of this test: it is independent of the audio pipeline.
    monkeypatch.setattr(svc, "_ensure_analyzer", lambda cam: None)

    pair = {"deviceID": CAM, "streaming": True, "streamUrl": "rtsp://cam/speech-hold", "audio": True}
    await svc._dispatch_rpc("OnvifStreamControl", pair)
    cam = svc._cameras[CAM]
    assert cam.audio_vad_task is None  # Protect has not enabled alrmSpeak yet
    await svc._dispatch_rpc("ChangeAudioEventsSettings", _settings(1))
    await _wait_for(lambda: len(_audio(sent)) >= 1)
    assert _audio(sent)[0]["alrmSpeak"] == "enter"

    # RTSP URL change while speech is active: leave flushed, VAD restarted on the new URL
    await svc._dispatch_rpc("OnvifStreamControl", {**pair, "streamUrl": "rtsp://cam/speech-hold?v=2"})
    assert [e["alrmSpeak"] for e in _audio(sent)] == ["enter", "leave"]
    await _wait_for(lambda: len(started_urls) == 2)
    assert started_urls[-1].endswith("?v=2") and cam.audio_speak_enabled
    await _wait_for(lambda: len(_audio(sent)) >= 3)
    assert _audio(sent)[2]["alrmSpeak"] == "enter" and _audio(sent)[2]["eventId"] == 2

    # Unpair: stops VAD and flushes leave
    await svc._dispatch_rpc("OnvifStreamControl", {"deviceID": CAM, "streaming": False})
    assert cam.audio_vad_task is None and CAM not in svc._cameras
    assert [e["alrmSpeak"] for e in _audio(sent)][-1] == "leave"
    assert _audio(sent)[-1]["eventId"] == 2

    # Re-pair, enable, then ResetAIPortStreams
    await svc._dispatch_rpc("OnvifStreamControl", pair)
    cam = svc._cameras[CAM]
    await svc._dispatch_rpc("ChangeAudioEventsSettings", _settings(1))
    n_before = len(_audio(sent))
    await _wait_for(lambda: len(_audio(sent)) > n_before)
    task = cam.audio_vad_task
    await svc._dispatch_rpc("ResetAIPortStreams", {})
    assert task is not None and task.done() and cam.audio_vad_task is None
    assert _audio(sent)[-1]["alrmSpeak"] == "leave"
    assert svc._cameras == {}

    # Re-pair with audio=False: no VAD even though Protect previously enabled it
    await svc._dispatch_rpc("OnvifStreamControl", {**pair, "audio": False})
    await svc._dispatch_rpc("ChangeAudioEventsSettings", _settings(1))
    assert svc._cameras[CAM].audio_vad_task is None
    await svc.stop()


async def test_silent_audio_backs_off_without_affecting_video(tmp_path: Path, monkeypatch, caplog):
    monkeypatch.setattr(aiport_mod, "AUDIO_VAD_FIRST_READ_TIMEOUT", 0.3)
    monkeypatch.setattr(aiport_mod, "AUDIO_VAD_SILENT_BACKOFFS", (0.05, 0.1))
    svc = _service(tmp_path)
    sent = _capture(svc)
    spawned: list[int] = []
    real_exec = asyncio.create_subprocess_exec

    async def counting_exec(*args: Any, **kw: Any):
        proc = await real_exec(*args, **kw)
        spawned.append(proc.pid)
        return proc

    monkeypatch.setattr(aiport_mod.asyncio, "create_subprocess_exec", counting_exec)
    cam = PairedCameraState(device_id=CAM, stream_url="rtsp://cam/silent", audio=True)
    video_gate = asyncio.Event()
    cam.analyzer_task = asyncio.create_task(video_gate.wait())
    svc._cameras[CAM] = cam
    caplog.set_level("DEBUG", logger="keystone.aiport")
    await svc._dispatch_rpc("ChangeAudioEventsSettings", _settings(1))
    await _wait_for(lambda: len(spawned) >= 3, timeout=10)
    assert cam.audio_vad_task is not None and not cam.audio_vad_task.done()
    assert not cam.analyzer_task.done()
    assert _audio(sent) == []
    info = [r for r in caplog.records if "no audio" in r.getMessage() and r.levelname == "INFO"]
    assert len(info) == 1  # logged once at INFO, then DEBUG
    await svc._stop_camera_pipelines(cam)
    assert cam.audio_vad_task is None
    for pid in spawned:
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)


async def test_service_construction_does_not_load_vad_model(tmp_path: Path):
    cfg = Config(state_dir=tmp_path / "state")
    cfg.aiport.enabled = True
    cfg.resolve_defaults()
    svc = AiPortService(cfg, expected_fingerprint="0" * 64, detector=_FakeDetector())  # type: ignore[arg-type]
    assert isinstance(svc.audio_vad, SileroVadDetector)
    assert not svc.audio_vad.ready
    assert svc.audio_vad.model_dir == Path(cfg.aiport.audio_vad_model_dir)
    assert not svc.audio_vad.model_dir.exists()


# --------------------------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------------------------


def test_config_defaults_and_env_overrides(tmp_path: Path, monkeypatch):
    cfg = Config(state_dir=tmp_path / "state").resolve_defaults()
    ap = cfg.aiport
    assert ap.audio_vad_enabled is True and ap.audio_vad_auto_download is True
    assert ap.audio_vad_threads == 1 and ap.audio_vad_threshold == 0.55
    assert (ap.audio_vad_min_speech_ms, ap.audio_vad_hangover_ms) == (600, 2000)
    assert ap.audio_vad_max_event_seconds == 90.0
    assert ap.audio_vad_model_dir == str(cfg.state_dir / "models" / "silero-vad")

    monkeypatch.setenv(env_var("STATE_DIR"), str(tmp_path / "s2"))
    env = {
        "AIPORT_AUDIO_VAD_ENABLED": "false",
        "AIPORT_AUDIO_VAD_MODEL_DIR": str(tmp_path / "vadmodels"),
        "AIPORT_AUDIO_VAD_AUTO_DOWNLOAD": "0",
        "AIPORT_AUDIO_VAD_THREADS": "2",
        "AIPORT_AUDIO_VAD_THRESHOLD": "0.7",
        "AIPORT_AUDIO_VAD_MIN_SPEECH_MS": "400",
        "AIPORT_AUDIO_VAD_HANGOVER_MS": "1500",
        "AIPORT_AUDIO_VAD_MAX_EVENT_SECONDS": "45",
    }
    for key, val in env.items():
        monkeypatch.setenv(env_var(key), val)
    cfg = load_config(None)
    ap = cfg.aiport
    assert ap.audio_vad_enabled is False and ap.audio_vad_auto_download is False
    assert ap.audio_vad_model_dir == str(tmp_path / "vadmodels")
    assert (ap.audio_vad_threads, ap.audio_vad_threshold) == (2, 0.7)
    assert (ap.audio_vad_min_speech_ms, ap.audio_vad_hangover_ms) == (400, 1500)
    assert ap.audio_vad_max_event_seconds == 45.0


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("audio_vad_threads", 0),
        ("audio_vad_threshold", 1.5),
        ("audio_vad_threshold", 0.0),
        ("audio_vad_min_speech_ms", 10),
        ("audio_vad_hangover_ms", 50),
        ("audio_vad_max_event_seconds", 1.0),
    ],
)
def test_config_rejects_out_of_range_audio_vad(tmp_path: Path, field: str, value: Any):
    cfg = Config(state_dir=tmp_path / "state")
    setattr(cfg.aiport, field, value)
    with pytest.raises(ValueError, match=field):
        cfg.resolve_defaults()


def test_config_coerces_yaml_strings(tmp_path: Path):
    cfg = Config(state_dir=tmp_path / "state")
    cfg.aiport.audio_vad_enabled = "off"  # type: ignore[assignment]
    cfg.aiport.audio_vad_threshold = "0.6"  # type: ignore[assignment]
    cfg.resolve_defaults()
    assert cfg.aiport.audio_vad_enabled is False and cfg.aiport.audio_vad_threshold == 0.6
