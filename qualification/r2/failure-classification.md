# R2 failure classification

Scope is the isolated integration worktree. R1 c50a13c and the upstream
fdbed5e tree were tested independently using the same local AIO test image.
The original failing test names and abbreviated errors are retained below.
No live Preview, camera, or Protect instance was used for fault injection.

| Test or group | Classification | Evidence and disposition |
| --- | --- | --- |
| `test_motion_replay_rounds_half_samples_like_ffmpeg` | Implementation-specific assertion | The upstream expectation relies on synthetic FPS rounding. Real H.264/HEVC frame identities, PTS, irregular intervals and FLV replay are exercised by `test_analyzer_media_sampling.py`. |
| VA-API sync, filter and fallback tests | Implementation-specific assertions and real fallback defect | The old filter strings and incomplete synthetic stderr did not exercise the new selector or sync failure. Fault injection covers sync timeout, retries and software fallback. A stalled VA-API hardware path now enters fallback. Physical hardware remains unverified. |
| Clock, replay, snapshots and queue tests | Mixed implementation-specific fixtures and runtime defects | Producer/consumer scheduling changed. Tests now use bounded queues, captured frame clocks and real source PTS. Reader lag, snapshot ownership and source cleanup were repaired. See assertion-changes.md. |
| `test_analyzer_preserves_frame_started_visit_across_split[idle-mid-visit]` | Runtime regression fixed | An empty tracker update ran before an admitted safety scan and expired a visit early. The empty update now occurs only for skipped scans. The original 118000 ms expectation passes. |
| `test_live_analyzer_keeps_snapshot_and_pts_alignment` | Implementation-specific timing assertions | Source PTS and the bounded producer replace the old midpoint and synchronous consumption. Fixed expected values are derived from source picture time and queue wait. Independent timing examples and the original snapshot and timestamp checks pass. An earlier proposed self-derived assertion was rejected because it weakened the independent gate. |
| `test_parked_analyzer_keeps_smart_detection_and_package_followups[courier-leaves]` | Test fixture scheduling mismatch, resolved | The fixture waited for a wake when `waiting_for_motion` became true before the consumer completed an admitted scan and parked. The trace showed all three package scans at 100, 104 and 109 s, with no park yet. Independent actual-analyzer tests verify admitted scans, leaves, snapshots and eventual parking before the fixture was corrected. Original event assertions remain; the complete suite now passes. |
| `test_small_motion_triggers_crops_without_touching_snapshot_pipe_on_idle_frames[0,1]` | Fixture signature mismatch fixed | The snapshot stub lacked the source sequence parameter to `retain`. The corrected crop module passes with unchanged event and snapshot assertions. |
| `test_full_release_requires_macos_and_homebrew_but_preview_stays_fast` | Fork release gate lost in merge | Restored the read-only Homebrew qualification and CI dependency. Targeted workflow tests passed. R1 strict qualification remains required. |
| `test_animal_summary_no_vision_and_stored_repeat`, `test_animal_summary_shadow_changed_during_lookup` | Test fixture scheduling and database timeout | The isolated run hit the real short worker deadline. Deterministic tests use the actual SQLite lookup and processing inline. Production timeouts remain unchanged. Targeted tests passed. |
| Physical VA-API | Environment dependency | RS820+ has no usable Intel GPU. Software fault injection is available. Hardware qualification remains pending on an appropriate host. |

The earlier full non-AI-Port partition produced 4986 passed, 9 skipped and
3 failed before the last fixes. It is not a final passing result. The original
AI-Port partition produced 388 passed and 18 failed before subsequent fixes.
The current partition results must be read from qualification.md.

## Retained failure excerpt

The pre-correction full run reported the following failure.

```text
TimeoutError
AssertionError: (113, True, [], [99, 100, 101, 104, 109, 110, 111, 112, 113], [100, 104, 109])
FAILED tests/test_aiport.py::test_parked_analyzer_keeps_smart_detection_and_package_followups[courier-leaves]
5400 passed, 9 skipped, 1 failed in 1580.43s
```
