# Keystone stream-analysis status contract

This document describes the additive read-only API fields for a future HardwareStatus Client. It does not change or require a change in the HardwareStatus repository.

## Compatibility and access

The existing `GET /api/status` response remains intact. The stream-selection state is exposed under each `aiport.pairedCameras[]` entry as `analysisStream`, with `schemaVersion: 1`. Existing `profileDiscovery`, camera, event and service fields remain available.

The Dashboard read API keeps its existing access behavior. Profile refresh and analysis configuration writes use separate authenticated management endpoints; clients must not infer write authorization from an IP allowlist. The status response never contains an RTSP URI, RTSP credentials, ONVIF password, authentication token, API key or certificate material.

For compatibility, `profileDiscovery.profiles[].token` and the `analysisStream` `*ProfileToken` fields contain ONVIF Media Profile selectors for the local Dashboard. They are not credentials. External collectors should use `analysisStream.availableProfiles[].profileId` and `selectedAnalysisProfile`, which are opaque stable identifiers, and should not copy Profile tokens into their own public status endpoints.

## Field contract

All timestamps are RFC 3339 UTC strings. Unknown measurements are `null`; they are never filled from ONVIF or Protect declarations. `analysisStream` is runtime status, not a configuration-write resource.

| Field | Source and meaning | Unit / time scope | Unknown or status semantics |
|---|---|---|---|
| `schemaVersion` | Version of this nested contract | Integer | Current value `1` |
| `deviceId` | Existing paired Protect camera identity | Stable Keystone camera ID | Absent when unpaired |
| `pairingGeneration` | In-memory generation incremented when the paired source changes | Integer | Changes invalidate in-flight ONVIF work |
| `counterEpoch` | Time the current paired-camera state object was created | RFC 3339 UTC | Frame and detection counts accumulate from this epoch |
| `activeAnalysisStream` | Input that is producing analyzer frames | `protect_paired` or `onvif_profile` | `null` until the selected input has produced an analyzer frame; use `selectedAnalysisProfile` for requested mode |
| `selectedAnalysisProfile` | Stable opaque profile ID, or `follow_protect_paired_stream` | Configuration state | Preserved but not trusted until restart revalidation completes |
| `activeAnalysisProfile` | Opaque ID used by the analyzer after it has produced a frame | Runtime state | `null` until a selected profile is active |
| `status` | Analyzer task, child-process and fresh-frame state | `active`, `starting`, `degraded`, `stalled`, `reconnecting`, `revalidating`, `failed`, `stopped` | `active` requires both the analyzer task and FFmpeg process plus a fresh frame |
| `statusReason` | Stable health reason such as stale frame, below-target FPS, or stopped analyzer task | Safe reason code | `null` when the reported state has no additional reason |
| `failure` | Safe fixed reason code | No unit | `null` when there is no current failure; contains no exception or URL text |
| `switchFailure` | Last profile-switch failure reason | Safe fixed reason code | `null` after a successful switch; preserved while the previous analysis source is restored |
| `readerRunning` / `readerProcessAlive` | Analyzer FFmpeg child-process liveness | Boolean | Does not imply the owning task or frame delivery is healthy |
| `readerTaskRunning` | Analyzer coroutine/task liveness | Boolean | A live child without its owner is reported as failed |
| `readerPid` | Analyzer FFmpeg process ID | PID | `null` when the process is stopped |
| `readerGeneration` | Analyzer child-process generation | Integer | Increments when the analyzer child starts |
| `readerStartedAt` / `readerLastExitAt` | Analyzer child lifecycle timestamps | RFC 3339 UTC | `null` before a process starts or exits |
| `readerLastExitCode` | Last child process exit status | Integer | `null` if the child has not exited |
| `readerFirstFrameLatencyMs` | Delay from child process start to its first JPEG frame | Milliseconds | `null` until a child produces a frame |
| `readerLastFrameAgeSeconds` | Age of the last analyzer frame | Seconds | `null` before a frame; stale frame makes the reader `stalled` |
| `readerLastFailure` | Stable reason for the last reader exit | Safe reason code | `null` when no reader failure was recorded |
| `readerLastExitGeneration` / `readerLastExitPid` / `readerLastExitSignal` | Process generation, PID and terminating signal for the latest exit | Integer; signal number is `null` for normal exit | `null` when unavailable or before the first exit |
| `readerLastExitInitiator` | Supervisor-side cause such as `ffmpeg_stdout_eof`, `reader_read_timeout`, `task_cancelled`, or pairing/pipeline retirement | Safe reason code | `null` before an exit; not a diagnosis of upstream camera cause |
| `readerLastExitSource` | Whether the process exited before cleanup or the supervisor requested termination | `process_exited_before_cleanup` or `supervisor_requested_termination` | `null` before an exit |
| `readerLastCleanupRequested` / `readerLastCleanupDurationMs` | Whether the child was still alive at cleanup and time spent reaping it | Boolean; milliseconds | `null` before cleanup |
| `readerLastStderrCategory` / `readerLastException` | Bounded FFmpeg error category and Python exception class | Safe category/class strings | Raw stderr, URL text and exception messages are never returned |
| `readerLastRunSeconds` / `readerLastRunFrames` | Duration and output JPEG count for the previous child generation | Seconds and frames | `null` before an exit |
| `readerCurrentGenerationFrameCount` / `readerCurrentGenerationFps` | Output frames consumed from the current child generation | Frames and rolling frames/s, maximum 60-second sample window | FPS is `null` until at least two frame timestamps exist; it is not camera packet FPS |
| `readerOutputFrameAt` / `readerOutputFrameAgeSeconds` | Time Keystone parsed the most recent JPEG from FFmpeg stdout and elapsed time since then | RFC 3339 UTC; seconds | This is output freshness, not camera capture-time age; source PTS/packet age may be unobservable |
| `readerOutputCondition` | Evidence-based reader output state, including waiting for first frame, stale/incomplete FFmpeg output, shared relay input stale, queue backpressure, or active inference | Safe status code | Direct RTSP packet delivery is not inferred from process liveness |
| `readerLoopStage` / `readerLoopStageAgeSeconds` / `readerActiveOperation` / `readerProcessingDurationMs` | Current Analyzer stage and duration; operation is `yolox`, `package`, `face` or `lpr` while that consumer call is in flight | Safe stage/operation; seconds and milliseconds | `null` when there is no current stage/operation; durations do not include camera capture age |
| `readerStdoutReadWaitSeconds` / `readerStdoutLastReadWaitMs` | Current wait for FFmpeg stdout and duration of the most recent completed read | Seconds and milliseconds | `null` when not currently waiting or no completed read exists |
| `readerInputMode` / `readerInputPacketVisibility` | Analyzer input path and the input observation actually available to Keystone | `direct_rtsp` or `shared_flv`; `not_exposed_by_ffmpeg_pipe` or `relay_video_tags_observed` | Direct RTSP packet delivery is explicitly not observable through the JPEG pipe |
| `readerSourceVideoTagAgeSeconds` | Age of the latest video tag observed on a shared FLV subscription | Seconds | `null` for direct RTSP or before a shared relay video tag is observed |
| `readerRelayQueueDepth` / `readerRelayQueueBytes` / `readerRelayQueueCapacity` | Bounded local FLV subscription queue feeding an Analyzer decoder | Tags, bytes and tags | `null` when no shared local subscription exists |
| `readerPendingOutputBytes` | Incomplete bytes retained by the JPEG framing parser after the current stdout chunk | Bytes | Does not measure bytes waiting in the OS pipe |
| `readerRestarts` | Count of Analyzer child generations started after the first, accumulated for this camera state | Count since `counterEpoch` | Includes normal EOF/reconnect generations; it is not an unexpected-restart counter |
| `analysisInputRelayRestarts` / `protectRelayRestarts` | Restart counters for the analysis-only input relay and original Protect relay | Count since `counterEpoch` | These counters remain separate |
| `readerQueueOverflows` | Local analysis fan-out queue overflow count | Count since `counterEpoch` | Zero before overflow |
| `readerRelayRunning` | Whether the analysis input relay is currently running | Boolean | Separate from analyzer child liveness |
| `fallbackCount` | Candidate validation or superseded switch failures | Count since camera state creation | This does not mean the analyzer silently switched back to the Protect stream |
| `lastSwitch` | Last committed analysis-source selection time | RFC 3339 UTC | `null` before a setting is changed |
| `protectDeclared` | Width, height, FPS and audio supplied in Protect's pairing message | Pixels, frames/s, boolean | Codec and bitrate are `null` because Protect did not provide them |
| `observedPairedStream` | FFprobe sample of the original Protect shared relay | Codec, pixels, estimated frames/s, estimated kbit/s, sample duration | `null` until the paired relay can be sampled |
| `declared` | ONVIF VideoEncoderConfiguration for the selected Profile, or Protect declaration when following Protect | Pixels, frames/s, kbit/s | Unknown component remains `null` |
| `observed` | FFprobe measurements for the selected Profile, or paired shared relay when following Protect | Codec, pixels, estimated frames/s, estimated kbit/s, sample duration | `null` before measurement |
| `observedAt` | Capture time attached when the active reader or FFprobe actually observes stream metadata | RFC 3339 UTC | `null` when no media observation exists; use `profileDiscoveryTimestamp` for the ONVIF refresh time |
| `profileDiscoveryStatus` | ONVIF refresh lifecycle | `not_requested`, `discovering`, `ready`, `partial`, `no_verified_profiles`, `unavailable` | `ready` means discovery and listed probes completed; it does not mean every Profile is playable |
| `profileDiscoveryTimestamp` | Completion time of the most recent ONVIF refresh | RFC 3339 UTC | `null` before completion |
| `availableProfiles[]` | Same-source ONVIF Media Profiles | See per-profile fields below | Empty list means no Profile passed source binding; it is not proof the camera has no other Profiles |
| `availableProfiles[].profileId` | SHA-256-derived opaque ID bound to `deviceId`, `SourceToken` and Profile token | Stable string | `null` if a verified source binding is unavailable |
| `availableProfiles[].status` | Discovery/playback/view status | `discovered`, `source_matched`, `playable`, `not_observed`, `incompatible` or `failed` | `playable` alone is insufficient: `viewCompatible` must also be `true` |
| `availableProfiles[].discovered` / `sourceMatched` / `playable` | Separate progress flags | Boolean | Discovery is never equated with playability |
| `availableProfiles[].selected` / `active` | Requested selection and current analyzer use | Boolean | `selected` may be true while `active` is false during startup or failure |
| `availableProfiles[].declared` | ONVIF codec, dimensions, FPS, bitrate and audio capability | Pixels, frames/s, kbit/s | Unknown declaration component is `null` |
| `availableProfiles[].observed` | FFprobe measurements from that Profile's RTSP URI | Codec, pixels, estimated frames/s and kbit/s | `null` when media was not observed |
| `availableProfiles[].observedAt` | Capture time attached to that profile's actual FFprobe measurement | RFC 3339 UTC | `null` when its media parameters were not observed |
| `availableProfiles[].playback` | Probe transport, media-packet, keyframe, decoded-frame and safe reason results | Counts and booleans | Does not contain raw FFmpeg output or URI |
| `inputResolution` | Measured input dimensions from the active mode's recent FFprobe result | Pixels | `null` until measured |
| `analysisResolution` | Dimensions parsed from the actual JPEG frame emitted to the detector | Pixels | `null` until a detector frame is read |
| `analysisResolutionMeasuredAt` | Time the current analyzer child first delivered an inspected frame, or its dimensions changed | RFC 3339 UTC | `null` until observed |
| `analysisMaxWidth` | Per-camera maximum analysis width, or the existing global default | Pixels | This is a configuration cap, not the actual frame width |
| `configuredAnalysisFps` / `configuredAnalysisMaxWidth` | Per-camera overrides | Frames/s and pixels | `null` means inherit the global default or existing Keystone configuration |
| `configuredSnapshotMaxWidth` / `effectiveSnapshotMaxWidth` | Per-camera snapshot-width override and current effective value | Pixels; `0` disables the separate larger snapshot output | Configured `null` means inherit |
| `effectivePackageDetection` / `configuredPackageDetection` | Package setting after Keystone availability and Protect's per-camera enabled-type authorization; plus nullable camera override | Boolean | `false` if the model is unavailable, disabled, or Protect did not enable package detection |
| `effectiveLprProvider` / `configuredLprProvider` | Current native LPR provider state and nullable camera override | `native`, `disabled`, or `unavailable` | OSD OCR is not accepted by the write API and is not implemented |
| `friendlyNameOverride` | Per-camera Dashboard label override | UTF-8 string | `null` means use existing Protect/configured name resolution |
| `analysisFpsTarget` | Per-camera target sampling rate, or the existing global default | Frames/s | Configuration value |
| `analysisFpsObserved` | Frames delivered to analysis over the rolling observation window | Frames/s | `null` until at least two frame timestamps exist |
| `analysisFpsWindowSeconds` | Rolling window for observed analysis FPS | Seconds | Current value `60` |
| `inferenceFpsObserved` | Successful detector invocation timestamps over the recent window | Inferences/s | `null` until at least two successful inference timestamps exist; failures have a separate counter |
| `inferenceCount` / `inferenceFailures` | YOLOX detector calls and failures | Count since camera state creation | Does not count detector boxes or Protect events |
| `inferenceLastMs` / `inferenceP50Ms` / `inferenceP95Ms` | Recent YOLOX execution time samples | Milliseconds, up to five minutes | `null` until a duration sample exists |
| `packageInferenceCount` / `packageInferenceAttempts` / `packageInferenceFailures` | Successful D-FINE scans, attempted scans, and failed scans | Count since camera state creation | Attempts = successful scans + failures; separate from package events |
| `packageInferenceLastMs` / `packageInferenceP50Ms` / `packageInferenceP95Ms` | Most recent and recent per-camera D-FINE scan duration | Milliseconds, up to five minutes for percentiles | Percentiles include successful and failed attempts; `null` until a duration sample exists |
| `lprInferenceCount` / `lprInferenceFailures` | Native LPR scan calls and failures | Count since camera state creation | Separate from recognized plates and Protect events |
| `lprInferenceLastMs` / `lprInferenceP50Ms` / `lprInferenceP95Ms` | Recent per-camera native LPR scan duration | Milliseconds, up to five minutes | `null` until a successful duration sample exists |
| `aiport.packageDetection.scanIntervalSeconds` | Configured base interval between package scans; person-follow-up scans may run sooner | Seconds | Does not include or predict follow-up scans |
| `decoderBackend` | FFmpeg decode backend attached to the active analyzer | `software`, `vaapi`, `videotoolbox`, or unknown backend | `null` before the first active decoded frame |
| `inferenceProvider` | Provider reported by the active detector | Provider string | `unknown` when provider is not known |
| `modelReady` | Detector model readiness | Boolean | `false` until loaded |
| `analysisLagMs` | Longest recent queue wait measured from the analyzer's reader timing | Milliseconds | Zero when no pending delay sample exists; event-clock equivalence still requires field validation |
| `frameCount` | Frames delivered to analyzer | Count since `counterEpoch` | Zero before frames are analyzed |
| `detectionCount` | Detector boxes emitted by inference, including package/plate boxes accepted into the frame result | Count since `counterEpoch` | Zero before inference |
| `eventCount` | Protect smart events emitted by this paired camera | Count since `counterEpoch` | Zero before events |
| `streamMismatch` / `streamMismatchFields` | Comparison of available declaration fields with measured stream fields | Nullable boolean plus per-field booleans | `null` when no field can be compared; `false` only when measured comparable fields match |

Profile `playback` facts and `viewCompatible` are runtime qualification results. A declaration, a same-source binding or a successful packet read alone does not authorize selection.

## Current implementation boundaries

`analysisStream` and the fields above are exposed additively in Keystone's `GET /api/status`. Global and per-camera settings are writable only through the authenticated Dashboard management API; this contract remains read-only. The API distinguishes reader process from task health, but the external HardwareStatus Client has not been integrated. Event-clock equivalence and real-camera multi-profile event mapping still require field qualification. Profiles without a proven matching source and view fail closed.
