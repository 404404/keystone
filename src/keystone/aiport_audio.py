"""AI Port speech detection (Protect ``alrmSpeak`` / ``EventSmartAudio``) via Silero VAD ONNX.

Silero VAD (MIT, https://github.com/snakers4/silero-vad) is a ~2 MB stateful voice-activity
model. One ``onnxruntime.InferenceSession`` is shared by every paired camera; each camera keeps
its own RNN ``state`` + 64-sample context (:class:`SileroVadStreamState`). Per-frame speech
probabilities feed :class:`SpeechEventTracker`, which turns them into the ``enter`` ->
``moving`` -> ``leave`` ``EventSmartAudio`` sequence UniFi Protect 7.3.74 expects.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

LOG = logging.getLogger(__name__)

# --------------------------------------------------------------------------------------------
# Pinned Silero VAD v6.3 ONNX (MIT). Fetched from an immutable commit and SHA-256 verified on
# download and again on every load. Graph contract (verified with onnxruntime):
#   inputs : input float32 [batch, 576]  (64-sample context + 512-sample window @ 16 kHz)
#            state float32 [2, batch, 128]
#            sr    int64   scalar (16000)
#   outputs: output float32 [batch, 1]   (speech probability)
#            stateN float32 [2, batch, 128]
# --------------------------------------------------------------------------------------------
SILERO_VAD_REPO = "snakers4/silero-vad"
SILERO_VAD_COMMIT = "63d4a2a7bfce8cd9bb39ed8fa0afcb5236d73e01"  # tag v6.3
SILERO_VAD_FILENAME = "silero_vad.onnx"
SILERO_VAD_URL = (
    f"https://raw.githubusercontent.com/{SILERO_VAD_REPO}/{SILERO_VAD_COMMIT}"
    f"/src/silero_vad/data/{SILERO_VAD_FILENAME}"
)
SILERO_VAD_SHA256 = "f6f4407b41e05e277e7f5cfd9b9ae957b1dfe763c6076a934734c0b448e09b31"
SILERO_VAD_SIZE = 2_204_103

SAMPLE_RATE = 16_000
WINDOW_SAMPLES = 512  # 32 ms per Silero frame at 16 kHz
CONTEXT_SAMPLES = 64
FRAME_MS = WINDOW_SAMPLES * 1000 // SAMPLE_RATE  # 32
STATE_SHAPE = (2, 1, 128)

# Protect 7.3.74 AUDIO_TYPES. onAudioAlarm only closes an audio event when *every* one of these
# keys is present and set to "leave" or "none", so each EventSmartAudio must carry all nine.
ALL_PROTECT_AUDIO_TYPES: tuple[str, ...] = (
    "alrmSmoke",
    "alrmCmonx",
    "alrmSiren",
    "alrmBabyCry",
    "alrmSpeak",
    "alrmBark",
    "alrmBurglar",
    "alrmCarHorn",
    "alrmGlassBreak",
)
SPEAK_TYPE = "alrmSpeak"
AUDIO_EDGES = ("enter", "moving", "leave")

MIN_DBFS = -90.0
USER_AGENT = "keystone-aiport-audio/1.0"


# --------------------------------------------------------------------------------------------
# Wire schema
# --------------------------------------------------------------------------------------------


def rms_to_dbfs(rms: float) -> float:
    """RMS of float samples in [-1, 1] -> dBFS clamped to [-90, 0]."""
    if not math.isfinite(rms) or rms <= 0.0:
        return MIN_DBFS
    return float(min(0.0, max(MIN_DBFS, 20.0 * math.log10(rms))))


def dbfs_to_level(db: float) -> int:
    """Map dBFS [-90, 0] linearly onto Protect's 0..100 ``levels`` scale."""
    db = min(0.0, max(MIN_DBFS, float(db)))
    return int(round((db - MIN_DBFS) / -MIN_DBFS * 100.0))


def build_smart_audio_payload(
    *,
    device_id: str,
    edge: str,
    event_id: int,
    clock_wall: int,
    clock_stream: int,
    clock_monotonic: int,
    level_db: float,
    levels: int | None = None,
    audio_type: str = SPEAK_TYPE,
) -> dict[str, Any]:
    """Build a Protect 7.3.74 ``EventSmartAudio`` payload (all nine AUDIO_TYPES keys present)."""
    if edge not in AUDIO_EDGES:
        raise ValueError(f"edge must be one of {AUDIO_EDGES} (got {edge!r})")
    if audio_type not in ALL_PROTECT_AUDIO_TYPES:
        raise ValueError(f"unknown Protect audio type {audio_type!r}")
    db = min(0.0, max(MIN_DBFS, float(level_db)))
    payload: dict[str, Any] = {
        "deviceID": str(device_id).strip().upper(),
        "clockMonotonic": int(clock_monotonic),
        "clockStream": int(clock_stream),
        "clockStreamRate": 1000,
        "clockWall": int(clock_wall),
        "eventId": int(event_id),
        "leveldB": round(db, 2),
        "levels": int(dbfs_to_level(db) if levels is None else max(0, min(100, int(levels)))),
        "loudNoise": "none",
        "soundLoss": "none",
    }
    for key in ALL_PROTECT_AUDIO_TYPES:
        payload[key] = edge if key == audio_type else "none"
    return payload


# --------------------------------------------------------------------------------------------
# Speech event state machine
# --------------------------------------------------------------------------------------------


class SpeechEventTracker:
    """Turn per-frame (32 ms) speech probabilities into enter / moving / leave events.

    * ``enter`` once speech has been sustained for ``min_speech_ms`` (gaps up to
      ``candidate_gap_ms`` are tolerated); its clocks are backdated by ``min_speech_ms``.
    * ``moving`` every ``heartbeat_interval_ms`` while speech continues.
    * ``leave`` after ``hangover_ms`` without speech, or once the event reaches
      ``max_event_seconds``; a new event cannot start for ``cooldown_ms`` afterwards.

    Once active, frames at or above ``threshold - 0.15`` keep the event alive (Silero's
    recommended hysteresis), so a speaker trailing off does not flap the event.
    """

    def __init__(
        self,
        device_id: str,
        *,
        threshold: float = 0.55,
        min_speech_ms: int = 600,
        hangover_ms: int = 2000,
        max_event_seconds: float = 90.0,
        heartbeat_interval_ms: int = 15_000,
        cooldown_ms: int = 1000,
        candidate_gap_ms: int = 250,
    ) -> None:
        self.device_id = str(device_id).strip().upper()
        self.threshold = float(threshold)
        self.neg_threshold = max(0.01, self.threshold - 0.15)
        self.min_speech_ms = max(0, int(min_speech_ms))
        self.hangover_ms = max(0, int(hangover_ms))
        self.max_event_ms = max(1, int(float(max_event_seconds) * 1000))
        self.heartbeat_interval_ms = max(1, int(heartbeat_interval_ms))
        self.cooldown_ms = max(0, int(cooldown_ms))
        self.candidate_gap_ms = max(0, int(candidate_gap_ms))

        self.active = False
        self.event_id = 0
        self.events_started = 0
        self._candidate_ms = 0
        self._candidate_gap = 0
        self._candidate_peak_rms = 0.0
        self._event_start_mono = 0
        self._last_speech_mono = 0
        self._last_emit_mono = 0
        self._cooldown_until = -1
        self._peak_rms = 0.0
        self._last_rms = 0.0

    def _reset_candidate(self) -> None:
        self._candidate_ms = 0
        self._candidate_gap = 0
        self._candidate_peak_rms = 0.0

    def _payload(self, edge: str, wall_ms: int, stream_ms: int, mono_ms: int, rms: float) -> dict[str, Any]:
        return build_smart_audio_payload(
            device_id=self.device_id,
            edge=edge,
            event_id=self.event_id,
            clock_wall=max(0, int(wall_ms)),
            clock_stream=max(0, int(stream_ms)),
            clock_monotonic=max(0, int(mono_ms)),
            level_db=rms_to_dbfs(rms),
        )

    def _close(self, wall_ms: int, stream_ms: int, mono_ms: int) -> dict[str, Any]:
        payload = self._payload("leave", wall_ms, stream_ms, mono_ms, self._last_rms)
        self.active = False
        self._cooldown_until = mono_ms + self.cooldown_ms
        self._peak_rms = 0.0
        self._reset_candidate()
        return payload

    def update(
        self,
        prob: float,
        rms: float,
        *,
        wall_ms: int,
        stream_ms: int,
        mono_ms: int,
        frame_ms: int = FRAME_MS,
    ) -> list[dict[str, Any]]:
        """Feed one VAD frame (probability + RMS) observed at the given clocks."""
        self._last_rms = float(rms)
        events: list[dict[str, Any]] = []

        if not self.active:
            if mono_ms < self._cooldown_until:
                self._reset_candidate()
                return events
            if prob >= self.threshold:
                self._candidate_ms += frame_ms + self._candidate_gap
                self._candidate_gap = 0
                self._candidate_peak_rms = max(self._candidate_peak_rms, float(rms))
            elif self._candidate_ms > 0:
                self._candidate_gap += frame_ms
                if self._candidate_gap > self.candidate_gap_ms:
                    self._reset_candidate()
            if self._candidate_ms > 0 and self._candidate_ms >= self.min_speech_ms:
                self.active = True
                self.event_id += 1
                self.events_started += 1
                self._event_start_mono = mono_ms
                self._last_speech_mono = mono_ms
                self._last_emit_mono = mono_ms
                self._peak_rms = self._candidate_peak_rms
                back = self.min_speech_ms
                events.append(
                    self._payload(
                        "enter",
                        max(0, wall_ms - back),
                        max(0, stream_ms - back),
                        max(0, mono_ms - back),
                        self._peak_rms,
                    )
                )
                self._reset_candidate()
            return events

        if prob >= self.neg_threshold:
            self._last_speech_mono = mono_ms
            self._peak_rms = max(self._peak_rms, float(rms))

        if mono_ms - self._last_speech_mono >= self.hangover_ms:
            events.append(self._close(wall_ms, stream_ms, mono_ms))
        elif mono_ms - self._event_start_mono >= self.max_event_ms:
            LOG.info(
                "Speech event %d on %s hit max_event_seconds; closing", self.event_id, self.device_id
            )
            events.append(self._close(wall_ms, stream_ms, mono_ms))
        elif mono_ms - self._last_emit_mono >= self.heartbeat_interval_ms:
            self._last_emit_mono = mono_ms
            events.append(self._payload("moving", wall_ms, stream_ms, mono_ms, self._peak_rms))
            self._peak_rms = 0.0
        return events

    def flush_leave(self, wall_ms: int, stream_ms: int, mono_ms: int) -> dict[str, Any] | None:
        """Emit ``leave`` if an event is open (stream stopped / disabled / disconnected)."""
        if not self.active:
            return None
        return self._close(wall_ms, stream_ms, mono_ms)


# --------------------------------------------------------------------------------------------
# Silero VAD ONNX runtime
# --------------------------------------------------------------------------------------------


@dataclass
class SileroVadStreamState:
    """Per-camera Silero RNN state, rolling context and leftover (<512) samples."""

    state: np.ndarray = field(default_factory=lambda: np.zeros(STATE_SHAPE, dtype=np.float32))
    context: np.ndarray = field(
        default_factory=lambda: np.zeros((1, CONTEXT_SAMPLES), dtype=np.float32)
    )
    pending: np.ndarray = field(default_factory=lambda: np.zeros(0, dtype=np.float32))

    def reset(self) -> None:
        self.state = np.zeros(STATE_SHAPE, dtype=np.float32)
        self.context = np.zeros((1, CONTEXT_SAMPLES), dtype=np.float32)
        self.pending = np.zeros(0, dtype=np.float32)


def pcm_s16le_to_float32(data: bytes) -> np.ndarray:
    """Little-endian signed 16-bit PCM -> float32 in [-1.0, 1.0)."""
    usable = len(data) - (len(data) % 2)
    return np.frombuffer(data[:usable], dtype="<i2").astype(np.float32) / 32768.0


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _download(url: str, dest: Path) -> None:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=300) as resp, dest.open("wb") as out:
        while True:
            chunk = resp.read(1 << 20)
            if not chunk:
                break
            out.write(chunk)


def ensure_silero_vad_model(
    model_dir: Path,
    *,
    auto_download: bool,
    url: str = SILERO_VAD_URL,
    sha256: str = SILERO_VAD_SHA256,
    filename: str = SILERO_VAD_FILENAME,
) -> Path:
    """Return a SHA-256-verified local Silero VAD model, downloading it atomically if allowed."""
    target = model_dir / filename
    if target.is_file():
        digest = _sha256_file(target)
        if digest == sha256:
            return target
        LOG.warning("Silero VAD model %s has unexpected SHA-256 %s; re-fetching", target, digest)
        target.unlink()
    if not auto_download:
        raise FileNotFoundError(
            f"Missing Silero VAD model {target} (aiport.audio_vad_auto_download is false)"
        )
    model_dir.mkdir(parents=True, exist_ok=True)
    part = target.with_name(target.name + ".part")
    LOG.info("Downloading Silero VAD %s -> %s", url, target)
    try:
        _download(url, part)
        digest = _sha256_file(part)
        if digest != sha256:
            raise RuntimeError(f"SHA-256 mismatch for {filename}: got {digest}, expected {sha256}")
        part.replace(target)
    finally:
        part.unlink(missing_ok=True)
    return target


class SileroVadDetector:
    """Lazily loaded, shared Silero VAD session; per-camera state lives in the caller."""

    def __init__(
        self,
        *,
        model_dir: Path,
        auto_download: bool = True,
        threads: int = 1,
        url: str = SILERO_VAD_URL,
        sha256: str = SILERO_VAD_SHA256,
        session_factory: Callable[[Path], Any] | None = None,
    ) -> None:
        self.model_dir = Path(model_dir)
        self.auto_download = bool(auto_download)
        self.threads = max(1, int(threads))
        self.url = url
        self.sha256 = sha256
        self._session_factory = session_factory
        self._session: Any = None
        self._prepare_lock = asyncio.Lock()
        self._sr = np.array(SAMPLE_RATE, dtype=np.int64)
        self.last_error: str | None = None
        self.frames_inferred = 0

    @property
    def ready(self) -> bool:
        return self._session is not None

    def _create_session(self, path: Path) -> Any:
        if self._session_factory is not None:
            return self._session_factory(path)
        import onnxruntime as ort

        opts = ort.SessionOptions()
        opts.intra_op_num_threads = self.threads
        opts.inter_op_num_threads = 1
        opts.log_severity_level = 3
        return ort.InferenceSession(str(path), sess_options=opts, providers=["CPUExecutionProvider"])

    def _load_sync(self) -> None:
        path = ensure_silero_vad_model(
            self.model_dir, auto_download=self.auto_download, url=self.url, sha256=self.sha256
        )
        # Re-verify immediately before load so a file swapped after the check is never trusted.
        digest = _sha256_file(path)
        if digest != self.sha256:
            raise RuntimeError(f"SHA-256 mismatch for {path}: got {digest}, expected {self.sha256}")
        session = self._create_session(path)
        names = {i.name for i in session.get_inputs()}
        if not {"input", "state", "sr"} <= names:
            raise RuntimeError(f"Unexpected Silero VAD inputs {sorted(names)}")
        self._session = session

    async def prepare(self) -> None:
        async with self._prepare_lock:
            if self._session is not None:
                return
            try:
                await asyncio.to_thread(self._load_sync)
                self.last_error = None
                LOG.info("Silero VAD ready (%s, %d thread)", SILERO_VAD_COMMIT[:12], self.threads)
            except Exception as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"
                raise

    def infer_frames_sync(self, stream: SileroVadStreamState, frames: np.ndarray) -> np.ndarray:
        """Run consecutive [N, 512] frames through Silero, carrying ``stream`` state."""
        if self._session is None:
            raise RuntimeError("Silero VAD is not prepared")
        frames = np.asarray(frames, dtype=np.float32).reshape(-1, WINDOW_SAMPLES)
        probs = np.zeros(len(frames), dtype=np.float32)
        for i, frame in enumerate(frames):
            x = np.concatenate([stream.context, frame[None, :]], axis=1)
            out, state = self._session.run(
                None, {"input": x, "state": stream.state, "sr": self._sr}
            )
            stream.state = np.asarray(state, dtype=np.float32)
            stream.context = x[:, -CONTEXT_SAMPLES:]
            probs[i] = float(np.asarray(out).reshape(-1)[0])
        self.frames_inferred += len(frames)
        return probs

    async def process(
        self, stream: SileroVadStreamState, samples: np.ndarray
    ) -> tuple[np.ndarray, np.ndarray]:
        """Append float32 samples; return (probabilities, RMS) for every complete 32 ms frame."""
        buf = np.concatenate([stream.pending, np.asarray(samples, dtype=np.float32).reshape(-1)])
        n = len(buf) // WINDOW_SAMPLES
        stream.pending = buf[n * WINDOW_SAMPLES :].copy()
        if n == 0:
            empty = np.zeros(0, dtype=np.float32)
            return empty, empty
        frames = buf[: n * WINDOW_SAMPLES].reshape(n, WINDOW_SAMPLES)
        rms = np.sqrt(np.mean(np.square(frames, dtype=np.float32), axis=1)).astype(np.float32)
        probs = await asyncio.to_thread(self.infer_frames_sync, stream, frames)
        return probs, rms

    def status(self) -> dict[str, Any]:
        return {
            "model": f"{SILERO_VAD_REPO}@{SILERO_VAD_COMMIT[:12]}",
            "ready": self.ready,
            "framesInferred": self.frames_inferred,
            "lastError": self.last_error,
        }
