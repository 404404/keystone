from keystone.aiport_pipeline import (
    ANALYZER_MAX_FRAME_AGE_SECONDS,
    ANALYZER_MAX_PROCESSING_SECONDS,
    ANALYZER_MAX_RESULT_AGE_SECONDS,
    AnalysisFrame,
    BoundedAnalysisFrameBuffer,
    analysis_frame_is_fresh,
    analysis_processing_is_within_deadline,
    analysis_result_expiry_reason,
    analysis_result_is_valid,
    bound_jpeg_buffer,
)


def _frame(sequence: int, payload: bytes, now: float = 1.0) -> AnalysisFrame:
    return AnalysisFrame("camera", 2, 3, sequence, payload, now, 1000, 500, 500)


def test_analysis_frame_freshness_uses_source_receive_time():
    frame = _frame(1, b"jpeg", now=10.0)
    assert analysis_frame_is_fresh(frame, 15.0)
    assert not analysis_frame_is_fresh(frame, 15.001)
    assert analysis_frame_is_fresh(frame, 20.0, max_age_seconds=10.0)


def test_queue_wait_and_consumer_processing_have_separate_budgets():
    frames = BoundedAnalysisFrameBuffer()
    assert frames.max_age_seconds == ANALYZER_MAX_FRAME_AGE_SECONDS == 5.0
    assert frames.max_processing_seconds == ANALYZER_MAX_PROCESSING_SECONDS == 12.0
    assert ANALYZER_MAX_RESULT_AGE_SECONDS == 17.0
    # A frame can wait only five seconds for admission; once admitted, its bounded
    # processing window is measured independently from that queue wait.
    assert analysis_frame_is_fresh(_frame(1, b"jpeg", now=10.0), 14.999)
    assert analysis_processing_is_within_deadline(15.0, 26.999)
    assert not analysis_processing_is_within_deadline(15.0, 27.001)
    frame = _frame(1, b"jpeg", now=10.0)
    assert analysis_result_is_valid(frame, 14.999, 26.99)
    assert not analysis_result_is_valid(frame, 14.999, 27.001)
    assert analysis_result_expiry_reason(frame, 14.999, 27.001) == "processing_deadline_exceeded"
    assert analysis_result_expiry_reason(
        frame, 21.0, 26.0, max_processing_seconds=12.0, max_result_age_seconds=15.0,
    ) == "result_age_exceeded"
    # Once admitted, model work may last over five seconds. The queue has already
    # enforced that limit before processing starts.
    admitted = _frame(2, b"jpeg", now=30.0)
    assert not analysis_frame_is_fresh(admitted, 37.0)
    assert analysis_result_is_valid(admitted, 30.0, 37.0)


async def test_bounded_buffer_drops_oldest_and_preserves_source_sequences():
    frames = BoundedAnalysisFrameBuffer(max_frames=2, max_bytes=6, max_frame_bytes=5)
    assert frames.offer(_frame(1, b"one")) == "queued"
    assert frames.offer(_frame(2, b"two")) == "queued"
    assert frames.offer(_frame(3, b"tri")) == "queued"

    assert frames.pending_sequences == (2, 3)
    assert frames.pending_bytes == 6
    assert frames.dropped["dropped_oldest"] == 1
    assert frames.peak_pending_count == 2
    assert frames.peak_pending_bytes == 6
    first = await frames.get(lambda: 1.0)
    second = await frames.get(lambda: 1.0)
    assert (first.source_sequence, second.source_sequence) == (2, 3)
    frames.close()
    assert await frames.get(lambda: 1.0) is None


async def test_bounded_buffer_expires_frames_and_rejects_oversize():
    frames = BoundedAnalysisFrameBuffer(max_frames=2, max_bytes=8, max_frame_bytes=4, max_age_seconds=2)
    assert frames.offer(_frame(1, b"old", now=1.0)) == "queued"
    assert frames.offer(_frame(2, b"x" * 5, now=3.0)) == "oversize"
    frames.close()
    assert await frames.get(lambda: 4.0) is None
    assert frames.dropped == {"oversize": 1, "expired": 1}
    assert frames.pending_bytes == 0


async def test_bounded_buffer_close_drains_but_invalidate_discards_generation():
    frames = BoundedAnalysisFrameBuffer(max_frames=2, max_bytes=8, max_frame_bytes=4)
    frames.offer(_frame(1, b"one"))
    frames.close()
    assert (await frames.get(lambda: 1.0)).source_sequence == 1
    assert await frames.get(lambda: 1.0) is None

    frames = BoundedAnalysisFrameBuffer(max_frames=2, max_bytes=8, max_frame_bytes=4)
    frames.offer(_frame(1, b"one"))
    frames.invalidate()
    assert await frames.get(lambda: 1.0) is None
    assert frames.dropped["generation_invalidated"] == 1


async def test_camera_buffers_keep_drop_accounting_independent():
    first = BoundedAnalysisFrameBuffer(max_frames=1, max_bytes=8, max_frame_bytes=8)
    second = BoundedAnalysisFrameBuffer(max_frames=1, max_bytes=8, max_frame_bytes=8)

    first.offer(_frame(1, b"first"))
    first.offer(_frame(2, b"newer"))
    second.offer(_frame(1, b"other"))

    assert first.pending_sequences == (2,)
    assert second.pending_sequences == (1,)
    assert first.dropped == {"dropped_oldest": 1}
    assert second.dropped == {}


def test_partial_jpeg_parser_buffer_is_bounded():
    buf = bytearray(b"prefix" + b"\xff\xd8" + b"x" * 20)
    assert bound_jpeg_buffer(buf, 25)
    assert bytes(buf) == b"\xff\xd8" + b"x" * 20
    buf = bytearray(b"x" * 30)
    assert bound_jpeg_buffer(buf, 10)
    assert buf == bytearray()
