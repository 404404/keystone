# Test function inventory

Counts are static function names, excluding parametrization and runtime collection.
- Upstream: 1804
- R1: 1445
- R2: 1968

## Upstream names absent from R2 (2)

- `tests/test_aiport.py::test_motion_replay_rounds_half_samples_like_ffmpeg`
- `tests/test_intel_packaging.py::test_gpu_workflow_builds_only_amd64_and_pushes_only_outside_prs`

## R1 names absent from R2 (2)

- `tests/test_control.py::test_review_runtime_stop_retries_search_after_cancelled_management_cleanup`
- `tests/test_worker.py::test_empty_detection_posts_empty_results`

## R2 names absent from both (11)

- `tests/test_aiport.py::test_idle_reader_finishes_admitted_scan_before_parking`
- `tests/test_aiport.py::test_motion_replay_selects_first_picture_in_each_time_bucket`
- `tests/test_aiport.py::test_package_followups_complete_before_reader_parks`
- `tests/test_aiport.py::test_retriggered_camera_alarm_preserves_visit_until_event_limit`
- `tests/test_aiport_detector.py::test_camera_alarm_duration_ends_at_last_observed_sighting`
- `tests/test_analysis_frame_clock.py::test_relay_clock_uses_captured_anchor_across_wall_clock_step`
- `tests/test_analysis_frame_clock.py::test_relay_lag_for_burst_and_blocked_consumer_uses_source_picture_time`
- `tests/test_analysis_frame_clock.py::test_relay_lag_includes_only_wait_after_frame_arrival`
- `tests/test_analyzer_media_sampling.py::test_real_flv_replay_clock_matches_selected_pictures`
- `tests/test_analyzer_media_sampling.py::test_real_media_sampler`
- `tests/test_analyzer_media_sampling.py::test_real_media_sampler_irregular`
