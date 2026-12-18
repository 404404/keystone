from dataclasses import replace

from keystone.aiport_pipeline import (
    AnalysisFrame,
    analysis_frame_lag_ms,
    analysis_frame_source_clock,
)


def test_relay_clock_uses_captured_anchor_across_wall_clock_step():
    frame = AnalysisFrame(
        camera_id="camera",
        analysis_generation=1,
        reader_generation=1,
        source_sequence=1,
        jpeg=b"",
        received_mono=1.0,
        received_wall_ms=120_250,
        stream_ms=70_400,
        frame_timeline_ms=0,
        relay_timing=(49_500, 0),
        relay_wall_ms=99_750,
    )
    assert analysis_frame_source_clock(frame, 120_250, 70_400, None) == (99_750, 49_500)
    assert analysis_frame_source_clock(frame, 120_250, 70_400, 105_000) == (105_000, 54_750)
    assert analysis_frame_source_clock(frame, 120_250, 70_400, 130_000) == (120_250, 70_000)
    assert analysis_frame_source_clock(replace(frame, relay_wall_ms=None), 120_250, 70_400, 110_000) == (
        110_000, 60_150,
    )
    assert analysis_frame_source_clock(replace(frame, relay_timing=None), 120_250, 70_400, None) == (
        120_250, 70_400,
    )


def test_relay_lag_includes_only_wait_after_frame_arrival():
    frame = AnalysisFrame(
        camera_id="camera", analysis_generation=1, reader_generation=1,
        source_sequence=1, jpeg=b"", received_mono=10.0, received_wall_ms=100_000,
        stream_ms=10_000, frame_timeline_ms=0, relay_timing=(9000, 250),
    )
    assert analysis_frame_lag_ms(frame, 10.0) == 250
    assert analysis_frame_lag_ms(frame, 12.0) == 2250
    assert analysis_frame_lag_ms(frame, 9.0) == 250
    assert analysis_frame_lag_ms(replace(frame, relay_timing=None), 12.0) is None


def test_relay_lag_for_burst_and_blocked_consumer_uses_source_picture_time():
    frame = AnalysisFrame(
        camera_id="camera", analysis_generation=1, reader_generation=1,
        source_sequence=1, jpeg=b"", received_mono=102.0, received_wall_ms=102_000,
        stream_ms=12_000, frame_timeline_ms=0, relay_timing=(11_500, 500),
    )
    # Source time 11.5 s, live time 12 s at arrival, then 2.25 s in the queue.
    assert analysis_frame_lag_ms(frame, 104.25) == 2750
    # A later source picture in the same burst has 0.5 s less decoder lag.
    assert analysis_frame_lag_ms(replace(frame, source_sequence=2, relay_timing=(12_000, 0)), 104.25) == 2250
