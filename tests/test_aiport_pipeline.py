from keystone.aiport_pipeline import (
    AnalysisFrame,
    BoundedAnalysisFrameBuffer,
    analysis_frame_is_fresh,
    bound_jpeg_buffer,
)


def _frame(sequence: int, payload: bytes, now: float = 1.0) -> AnalysisFrame:
    return AnalysisFrame("camera", 2, 3, sequence, payload, now, 1000, 500, 500)


def test_analysis_frame_freshness_uses_source_receive_time():
    frame = _frame(1, b"jpeg", now=10.0)
    assert analysis_frame_is_fresh(frame, 15.0)
    assert not analysis_frame_is_fresh(frame, 15.001)
    assert analysis_frame_is_fresh(frame, 20.0, max_age_seconds=10.0)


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
