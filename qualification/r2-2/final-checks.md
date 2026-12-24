# R2.2 final checks

## Changes after initial integration

- Preview and experimental video2 overlay support 5 or 10 FPS. Preview status
  reports availability, viewers, decoder state, measured FPS and bounded errors.
- Snapshot upload waits at most 750 ms for a matching in-flight enhancement;
  the original analysis image remains available. Generation is checked after
  asynchronous cropping and annotation. JPEG annotation runs in a worker
  thread. Cache size is encoded payload bytes, excluding Python
  object overhead. Matching uses estimated relay arrival-clock anchors.
- Overlay fallback retains its reason and restart count. Video1 remains on
  the original recording route.
- Hybrid OCR can trigger on vehicle entry independently of periodic cooldown.
  OCR is shadow-only and does not send plate text to Protect.

## Timing investigation

An isolated full run encountered a timeout in
`test_active_alarm_split_publishes_only_a_new_sighting[miss-after-deadline]`.
Five serial repeats passed on both R2.1 and the candidate. A separate replay
test, `test_sleeping_camera_replays_a_short_alarm[False-True-False]`, failed
once in five repeats on the unmodified R2.1 baseline and passed five times
on the candidate. The precise cause of the first timeout remains unknown.
No timeout, assertion or test was relaxed. A run with an inherited
`KEYSTONE_CONFIG` failed because `/data/config.yaml` was absent; subsequent
tests used a clean environment. Raw logs are retained outside the repository.

The clean two-worker full rerun passed 5,536 tests with 12 skipped. It started
before moving JPEG annotation to a worker thread; the final change then passed
Ruff, compilation and the real FFmpeg snapshot and preview/OCR targeted tests.
The two local OCR skips are due to missing Tesseract in the base test image;
the separate Tesseract environment passed all 10 OSD tests. Exact-SHA remote
qualification is required for the final commit.

The final Dashboard bundle passed typecheck, 91 unit tests and build. Oxlint
reported 3 warnings and no errors under the compatible emulated CPU. A fresh
Chromium run passed four real Analyzer switch cycles plus the authentication,
CSRF and cross-site checks against an isolated loopback fixture. The fixture
uses a synthetic detector; it does not qualify Protect or real-camera events.

## Final offline comparison

Three alternating 12-second formal windows per revision used the same synthetic
640x360 H.264 source, one YOLOX thread and 2 seconds of warmup. Each window
had 12 real sampled frames and 12 inference calls. Median total Python CPU
seconds were 13.085 (R2.1) and 13.067 (R2.2); FFmpeg CPU seconds were 0.452
and 0.456; peak Python RSS was 169.93 and 172.96 MiB. Total CPU includes
warmup. This does not qualify sustained field load or enabled features.

## Scope

No running Preview or production service was changed. Synthetic FFmpeg and
Tesseract tests do not establish real Protect interoperability, camera OSD
accuracy, sustained multi-camera capacity or recording continuity. Those
remain pending isolated field qualification. No formal release or image tag
was created by these checks.
