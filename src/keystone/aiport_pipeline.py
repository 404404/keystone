"""Bounded handoff from an analyzer's FFmpeg output reader to inference."""

from __future__ import annotations

import asyncio
import time
from collections import Counter, deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TypeVar
from weakref import WeakValueDictionary

T = TypeVar("T")


class FairInferenceGate:
    """Bound concurrent inference and take one slot per camera in FIFO order.

    Running native inference survives caller cancellation until it finishes.
    This keeps its slot occupied and prevents overlapping work for that camera.
    """

    def __init__(self, slots: int) -> None:
        self.capacity = max(1, slots)
        self._slots = asyncio.Semaphore(self.capacity)
        self.active = 0
        self.waiting = 0
        self.peak_active = 0
        self._camera_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        self._tasks: set[asyncio.Task] = set()

    async def run(self, camera_id: str, operation: Callable[[], Awaitable[T]]) -> T:
        lock = self._camera_locks.get(camera_id)
        if lock is None:
            lock = asyncio.Lock()
            self._camera_locks[camera_id] = lock
        started = False
        self.waiting += 1

        async def execute() -> T:
            nonlocal started
            async with lock, self._slots:
                started = True
                self.waiting -= 1
                self.active += 1
                self.peak_active = max(self.peak_active, self.active)
                try:
                    return await operation()
                finally:
                    self.active -= 1

        task = asyncio.create_task(execute())
        self._tasks.add(task)

        def finish(done: asyncio.Task) -> None:
            self._tasks.discard(done)
            if not started:
                self.waiting -= 1
            if not done.cancelled():
                done.exception()  # Retrieve errors even if the caller was cancelled.

        task.add_done_callback(finish)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            if not started:
                task.cancel()
            raise

    async def drain(self) -> None:
        while self._tasks:
            await asyncio.gather(*tuple(self._tasks), return_exceptions=True)

ANALYZER_PENDING_FRAMES = 2
ANALYZER_PENDING_BYTES = 8 * 1024 * 1024
ANALYZER_MAX_FRAME_BYTES = 8 * 1024 * 1024
ANALYZER_MAX_FRAME_AGE_SECONDS = 5.0  # Maximum wait before a frame starts processing.
ANALYZER_MAX_PROCESSING_SECONDS = 12.0  # Bounded per-frame work after consumer admission.
ANALYZER_MAX_RESULT_AGE_SECONDS = (
    ANALYZER_MAX_FRAME_AGE_SECONDS + ANALYZER_MAX_PROCESSING_SECONDS
)
ANALYZER_MAX_JPEG_BUFFER_BYTES = 8 * 1024 * 1024
FRAME_PROCESS_COMPLETED = "completed"
FRAME_PROCESS_GENERATION_INVALIDATED = "generation_invalidated"
FRAME_PROCESS_PROCESSING_DEADLINE = "processing_deadline_exceeded"
FRAME_PROCESS_RESULT_TOO_OLD = "result_age_exceeded"


@dataclass
class AnalysisFrame:
    """A decoded output frame with its original reader identity and capture clocks."""

    camera_id: str
    analysis_generation: int
    reader_generation: int
    source_sequence: int
    jpeg: bytes
    received_mono: float
    received_wall_ms: int
    stream_ms: int
    frame_timeline_ms: int
    relay_timing: tuple[int, int] | None = None
    enqueued_mono: float = 0.0
    clock_epoch: object | None = None
    frame_mono_ms: int | None = None
    relay_wall_ms: int | None = None


def analysis_frame_lag_ms(frame: AnalysisFrame, now_mono: float) -> int | None:
    """Add this frame's actual consumer wait to its captured decoder lag."""
    if frame.relay_timing is None:
        return None
    return frame.relay_timing[1] + max(0, round((now_mono - frame.received_mono) * 1000))


def analysis_frame_source_clock(
    frame: AnalysisFrame, wall_ms: int, stream_ms: int, last_wall_ms: int | None,
) -> tuple[int, int]:
    """Map a queued frame to its captured relay clock without moving behind the tracker."""
    if frame.relay_timing is None:
        return wall_ms, stream_ms
    source_ms = frame.relay_timing[0]
    if frame.relay_wall_ms is not None:
        anchored_wall_ms = min(wall_ms, frame.relay_wall_ms)
        corrected_wall_ms = anchored_wall_ms
        if last_wall_ms is not None:
            corrected_wall_ms = max(corrected_wall_ms, min(wall_ms, last_wall_ms))
        return corrected_wall_ms, source_ms + corrected_wall_ms - anchored_wall_ms
    behind_ms = max(0, stream_ms - source_ms)
    if last_wall_ms is not None:
        behind_ms = min(behind_ms, max(0, wall_ms - last_wall_ms))
    return wall_ms - behind_ms, stream_ms - behind_ms


def analysis_frame_is_fresh(
    frame: AnalysisFrame, now_mono: float, max_age_seconds: float = ANALYZER_MAX_FRAME_AGE_SECONDS,
) -> bool:
    """Return whether a source frame is still within the real-time processing age budget."""
    return now_mono - frame.received_mono <= max_age_seconds


def analysis_processing_is_within_deadline(
    processing_started_mono: float,
    now_mono: float,
    max_processing_seconds: float = ANALYZER_MAX_PROCESSING_SECONDS,
) -> bool:
    """Bound work after dequeue independently of the pending-queue age budget."""
    return now_mono - processing_started_mono <= max_processing_seconds


def analysis_result_is_valid(
    frame: AnalysisFrame,
    processing_started_mono: float,
    now_mono: float,
    *,
    max_processing_seconds: float = ANALYZER_MAX_PROCESSING_SECONDS,
    max_result_age_seconds: float = ANALYZER_MAX_RESULT_AGE_SECONDS,
) -> bool:
    """Check the processing and source-age budgets; the caller checks generation."""
    return (
        analysis_processing_is_within_deadline(
            processing_started_mono, now_mono, max_processing_seconds,
        )
        and now_mono - frame.received_mono <= max_result_age_seconds
    )


def analysis_result_expiry_reason(
    frame: AnalysisFrame,
    processing_started_mono: float,
    now_mono: float,
    *,
    max_processing_seconds: float = ANALYZER_MAX_PROCESSING_SECONDS,
    max_result_age_seconds: float = ANALYZER_MAX_RESULT_AGE_SECONDS,
) -> str | None:
    """Return the independent in-flight expiry limit that rejected the result."""
    if not analysis_processing_is_within_deadline(
        processing_started_mono, now_mono, max_processing_seconds,
    ):
        return FRAME_PROCESS_PROCESSING_DEADLINE
    if now_mono - frame.received_mono > max_result_age_seconds:
        return FRAME_PROCESS_RESULT_TOO_OLD
    return None


class BoundedAnalysisFrameBuffer:
    """Small latest-biased FIFO; offering a frame never waits for the consumer."""

    def __init__(
        self,
        *,
        max_frames: int = ANALYZER_PENDING_FRAMES,
        max_bytes: int = ANALYZER_PENDING_BYTES,
        max_frame_bytes: int = ANALYZER_MAX_FRAME_BYTES,
        max_age_seconds: float = ANALYZER_MAX_FRAME_AGE_SECONDS,
        max_processing_seconds: float = ANALYZER_MAX_PROCESSING_SECONDS,
    ) -> None:
        if (
            min(max_frames, max_bytes, max_frame_bytes) <= 0
            or max_age_seconds <= 0
            or max_processing_seconds <= 0
        ):
            raise ValueError("analysis buffer limits must be positive")
        self.max_frames = max_frames
        self.max_bytes = max_bytes
        self.max_frame_bytes = min(max_frame_bytes, max_bytes)
        self.max_age_seconds = max_age_seconds
        self.max_processing_seconds = max_processing_seconds
        self._frames: deque[AnalysisFrame] = deque()
        self._bytes = 0
        self._available = asyncio.Event()
        self._closed = False
        self.offered = 0
        self.enqueued = 0
        self.dequeued = 0
        self.completed = 0
        self.dropped: Counter[str] = Counter()
        self.last_drop_mono = 0.0
        self.peak_pending_count = 0
        self.peak_pending_bytes = 0

    @property
    def pending_count(self) -> int:
        return len(self._frames)

    @property
    def pending_bytes(self) -> int:
        return self._bytes

    @property
    def pending_sequences(self) -> tuple[int, ...]:
        return tuple(frame.source_sequence for frame in self._frames)

    def oldest_age(self, now: float) -> float | None:
        if not self._frames:
            return None
        return max(0.0, now - self._frames[0].enqueued_mono)

    def offer(self, frame: AnalysisFrame) -> str:
        """Queue a frame without awaiting; return its disposition."""
        self.offered += 1
        frame.enqueued_mono = frame.received_mono
        if self._closed:
            self.dropped["generation_invalidated"] += 1
            self.last_drop_mono = frame.received_mono
            return "generation_invalidated"
        if len(frame.jpeg) > self.max_frame_bytes:
            self.dropped["oversize"] += 1
            self.last_drop_mono = frame.received_mono
            self._available.set()
            return "oversize"

        while self._frames and frame.received_mono - self._frames[0].enqueued_mono > self.max_age_seconds:
            expired = self._frames.popleft()
            self._bytes -= len(expired.jpeg)
            self.dropped["expired"] += 1
            self.last_drop_mono = frame.received_mono
        while self._frames and (
            len(self._frames) >= self.max_frames
            or self._bytes + len(frame.jpeg) > self.max_bytes
        ):
            oldest = self._frames.popleft()
            self._bytes -= len(oldest.jpeg)
            self.dropped["dropped_oldest"] += 1
            self.last_drop_mono = frame.received_mono

        self._frames.append(frame)
        self._bytes += len(frame.jpeg)
        self.enqueued += 1
        self.peak_pending_count = max(self.peak_pending_count, len(self._frames))
        self.peak_pending_bytes = max(self.peak_pending_bytes, self._bytes)
        self._available.set()
        return "queued"

    async def get(self, now: Callable[[], float]) -> AnalysisFrame | None:
        """Return the next fresh frame, discarding stale entries before delivery."""
        while True:
            while self._frames:
                frame = self._frames.popleft()
                self._bytes -= len(frame.jpeg)
                current_mono = now()
                if current_mono - frame.enqueued_mono > self.max_age_seconds:
                    self.dropped["expired"] += 1
                    self.last_drop_mono = current_mono
                    continue
                self.dequeued += 1
                return frame
            if self._closed:
                return None
            self._available.clear()
            if self._frames or self._closed:
                continue
            await self._available.wait()

    def complete(self) -> None:
        self.completed += 1

    def record_drop(self, reason: str) -> None:
        self.dropped[reason] += 1
        self.last_drop_mono = time.monotonic()

    @property
    def closed(self) -> bool:
        return self._closed

    def invalidate(self, reason: str = "generation_invalidated") -> None:
        while self._frames:
            frame = self._frames.popleft()
            self._bytes -= len(frame.jpeg)
            self.dropped[reason] += 1
            self.last_drop_mono = time.monotonic()
        self._closed = True
        self._available.set()

    def close(self) -> None:
        """Finish input while allowing the consumer to drain still-fresh frames."""
        self._closed = True
        self._available.set()


def bound_jpeg_buffer(buffer: bytearray, max_bytes: int = ANALYZER_MAX_JPEG_BUFFER_BYTES) -> bool:
    """Trim an invalid/oversized partial image buffer; return whether data was discarded."""
    if len(buffer) <= max_bytes:
        return False
    start = buffer.rfind(b"\xff\xd8")
    if start >= 0 and len(buffer) - start <= max_bytes:
        del buffer[:start]
    else:
        buffer.clear()
    return True


def consumer_stall_due(*, now: float, started: float, last_completed: float, reader_frames: int,
                       timeout: float) -> bool:
    """A live reader has supplied frames but its consumer has stopped completing."""
    return (
        started > 0
        and reader_frames > 0
        and now - max(started, last_completed) >= timeout
    )
