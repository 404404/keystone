# Independent analysis and camera management

This document describes the independent-analysis branch implementation and its qualification limits. It is not a production deployment guide. Changes remain isolated from Keystone's Protect camera URL, recording routes, adoption identity, and Protect channel negotiation.

## Known limits and backlog

Standard 16:9 cameras are the current qualification target. Ultra-wide (including
32:9) and other nonstandard views may be rejected when source geometry or display
aspect cannot be verified against the paired stream. Keep those checks in place;
the Dashboard reports the eligibility reason and the actual active source. A
paired stream can require substantially more decoding work than a smaller stream.

Specialized cropping, distortion correction, stitching, and region mapping for
nonstandard views are a separate, lower priority backlog. They require independent
geometry and event validation before any such profile can be selected.

## B-group baseline

The read-only B-group report is frozen and its recorded file checksums were verified during collection. Its formal interval contains 361 samples from one standard camera using **Follow Protect paired stream**:

| Metric | B-group value |
|---|---:|
| Container CPU mean / P50 / P95 / max | 64.0% / 51.7% / 138.9% / 172.7% |
| Container working set mean | 1096.2 MiB |
| FFmpeg CPU mean | 44.9% |
| Keystone CPU mean | 17.1% |
| Analyzer frames added | 1989 |
| YOLOX / package / LPR detector runs added | 59 / 37 / 26 |
| CCT OCR runs added | 0 |
| Detection and event counts | No increase during the interval |

The source declares 2560x1440 at 25 FPS. The active RTSP input's codec, dimensions, and frame rate were **not observed** during this baseline. A 640x360 detector frame is an output size and does not prove a low-resolution input. No natural events occurred, so this report does not qualify detection accuracy or Protect event receipt. B2 must use a new report directory and the same collection tool; never rewrite the frozen report. B2 and C-group measurements are separate samples and must not be merged.

## Window-outside FPS drift investigation

The frozen report's checksums pass. Its separate post-window observations record analysis FPS of 0.14–0.59, FFmpeg PID changes, and roughly 94–137% one-core process CPU at three sparse checks. Frame and YOLOX counters still advanced. There is not enough process-identity, exit-code, queue-overflow, or same-window host-load evidence to determine why the reader slowed down. High FFmpeg CPU is consistent with decoder or CPU pressure, but does not prove either cause.

The B image's status implementation explains the misleading health fields: `active` used the last-frame timestamp and relay state, while `readerRunning` could be true because a relay was running even if the analyzer child was absent. `readerRestarts` reflected relay restarts rather than every analyzer FFmpeg child generation. This explains why the API could keep reporting active and show an unchanged restart count while process snapshots changed. The current branch reports task, child-process, and fresh-frame state separately and counts analyzer child generations. That corrects observability; it does not establish that the FPS drift is fixed until B2 is collected.

The historical Profile-refresh phase also records an `AttributeError` for `reset_geometry`, while the frozen source tree contains that tracker method. The available record has no traceback or runtime module hash, so the discrepancy remains unexplained; it is not described as a confirmed source fix.

## Analysis profile qualification

The default remains `follow_protect`. A different ONVIF Profile is eligible only when:

1. Its `SourceToken` matches the uniquely paired physical source.
2. Its own RTSP input has produced packets, a keyframe, and a decoded frame through the hardened media toolchain.
3. The paired Profile is identified from the Protect paired URI.
4. Its view can be mapped using matching source-configuration identity or explicit equal source bounds, rotation, and mirror, plus compatible displayed aspect ratio.

The paired media observation may be unknown when the shared Protect relay does not expose FFmpeg input metadata. In that case, compatibility uses the uniquely URI-matched ONVIF paired Profile's declared geometry, while the candidate still requires actual decoded media metadata. A matching physical source token alone is insufficient. Missing or conflicting source geometry remains unselectable.

Selection creates an analyzer-only reader. The analyzer reads that reader's local input; it does not continue consuming the shared Protect relay pipe. A candidate must produce a decoded frame before the setting is committed. The commit is tied to the pairing and analysis generations. A failed activation restores the previous selection. The original `cam.stream_url`, Protect `video1`/`video2`/`video3` outputs, and camera identity are not rewritten by this setting.

The status API distinguishes configured, declared, probed, active-reader, and detector-output values. `activeAnalysisStream` is null unless a live analyzer task and child process have delivered a fresh frame. The UI exposes discovery and playability separately and leaves failed or unproven profiles visible with a reason.

## Settings and management API

The Dashboard has a Settings page with Camera Settings, Global Defaults, Models / Runtime, and Diagnostics views. The Cameras table remains a compact runtime summary; detailed state is shown in a full-width row. Profile selection and runtime settings require the existing management password session, HTTPS, a same-origin request, a session cookie, and a CSRF token. The Dashboard client allowlist is only a network filter and does not grant configuration authority.

Management writes are:

| Route | Operation |
|---|---|
| `POST /api/management/session` | Create a short-lived management session after same-origin HTTPS password verification |
| `DELETE /api/management/session` | Revoke the session with CSRF validation |
| `POST /api/onvif/profiles/refresh` | Refresh a paired device's ONVIF profiles |
| `POST /api/analysis/profile` | Set a per-camera analysis mode and supported overrides |
| `POST /api/analysis/defaults` | Set global analysis defaults |

`analysis_profiles.json` schema version 2 stores global defaults and per-camera overrides. Version 1 camera settings are accepted and preserved; the next write emits version 2 atomically with restrictive file permissions. It stores a Profile token and source binding, not a resolved RTSP URI or credential. A persisted independent selection remains blocked until it is rediscovered and revalidated after pairing or process restart.

Current camera-level settings include analysis Profile, target FPS, max analysis width, snapshot max width, package enablement where Protect allows it, native LPR enablement, and a friendly-name override. Blank numeric values inherit the global default or existing Keystone configuration. Snapshot width `0` disables the separate larger snapshot output. Metadata-only settings do not restart the analysis reader. Numeric settings restart only readers that inherit a changed effective value. Protect's enabled detection types and zones remain authoritative.

Package detection remains available through the existing lazy D-FINE INT8 model and Protect permission checks. LPR has a provider-neutral `PlateObservation` contract and a native adapter over the existing shared detector/OCR sessions. Only `native` and `disabled` are selectable. Camera OSD OCR is not implemented, cannot be enabled through the API, and remains visibly unavailable. The current CCT alphabet lacks Chinese province-prefix characters; no OSD OCR or Protect event capability is claimed.

## Runtime and model status

The analysis status includes reader process/task liveness, PID, generation, start/exit times, first-frame latency, last-frame age, restart and queue-overflow counts, failed switches, and sampled analysis/inference rates. A child FFmpeg process without its owning analyzer task is reported as failed. Actual input media metadata comes from FFmpeg's input stream report or a bounded profile probe; detector JPEG dimensions are a separate output measurement.

YOLOX readiness is based on successful ONNX session and input initialization, and its inference counters count detector calls rather than resulting events. D-FINE remains lazy loaded; its scan and verification counters are reported independently. LPR model readiness describes the shared recognizer's sessions. A zero counter means no recorded calls in that process epoch, not that a model produced no detections.

## Current native LPR event path

The native provider calls the existing shared plate recognizer and wraps each `PlateDetection` in a provider-neutral `PlateObservation`, retaining the native result for the current tracker integration. The existing per-vehicle `PlateVoteTracker` chooses a stable read and `SmartDetectTracker.set_plate()` attaches it to the vehicle track. The tracker then builds the vehicle and license-plate descriptors and snapshots in `EventSmartDetect`, with the paired Keystone camera ID. `_record_plate()` also writes a separate local Dashboard/history activity entry.

These are separate milestones: model output, local tracker association, local LPR activity, and a completed `WebSocket.send_str()` call. The current event transport does not wait for a Protect acknowledgement. `eventsEmitted` therefore means Keystone sent the message on its authenticated session, not that Protect confirmed storage, exposed native plate search, or linked an exported recording. No real Protect event receipt or license-plate search qualification is claimed.

`PlateObservation.dedupe_key` identifies a camera/profile/plate identity without storing the plate text in the key. The adapter does not yet implement an observation-set lifecycle, OSD row disappearance confirmation, or an external event state machine. Native repeated reads continue to use the existing tracker/vote logic. OSD OCR remains unavailable until a Chinese-character-capable model, ROI calibration, real samples, event semantics, and permissioned UI have been qualified.

## Follow-up field qualification

Run each group with the same camera, Protect settings, detector model, target FPS, maximum analysis width, feature settings, and CPU/memory limits. Record the exact configuration and leave a five-minute warm-up out of each 30-minute sample window.

| Group | Mode | Purpose |
|---|---|---|
| A | Stable release, Follow Protect | Historical comparator; keep its original report |
| B2 | Qualified branch build, Follow Protect | Compare runtime and reader-health fixes against B |
| C1 | Independent playable ONVIF Profile only | Measure input-source change while all analysis settings stay fixed |
| C2 | C1 plus native LPR and separate high-resolution snapshot output disabled | Isolate those feature costs |
| C3 | Camera's native lower-resolution encoder configuration | Camera-side experiment; requires separate user approval and is outside this code change |
| D | C1 plus OSD OCR | Not scheduled until a Chinese-plate-capable OCR model, safe ROI UI, real OSD samples, and Protect event semantics are qualified |

For every group, report sample count, valid duration, missing samples, mean, P50, P95, max and min for container and process CPU, working-set and cache/RSS where available, PIDs/threads, network and block I/O. Record actual reader input, analysis output, inference counts/latency, reader restarts and queue pressure, event counters, and host background load. Keep paired RTSP/Protect route observations separate from the analyzer input.

The frozen B report is not a C-group test. It cannot establish sub-stream resource savings, Protect recording equivalence, event-coordinate mapping, event delivery, or model accuracy. Those require a real selected profile and actual Protect event recordings. No Preview image, full test suite, browser layout, or real-camera event result is claimed qualified by this document alone.
