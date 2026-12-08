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
| `status` | Analyzer state | Enum-like string | Current values include `active`, `starting`, `revalidating`, `failed` |
| `failure` | Safe fixed reason code | No unit | `null` when there is no current failure; contains no exception or URL text |
| `switchFailure` | Last profile-switch failure reason | Safe fixed reason code | `null` after a successful switch; preserved while the previous analysis source is restored |
| `readerRunning` | Current shared paired or dedicated analysis reader state | Boolean | `false` when stopped or not yet created |
| `readerRestarts` | Reader restart count accumulated for this camera state | Count since `counterEpoch` | Zero before a restart |
| `fallbackCount` | Candidate validation or superseded switch failures | Count since camera state creation | This does not mean the analyzer silently switched back to the Protect stream |
| `lastSwitch` | Last committed analysis-source selection time | RFC 3339 UTC | `null` before a setting is changed |
| `protectDeclared` | Width, height, FPS and audio supplied in Protect's pairing message | Pixels, frames/s, boolean | Codec and bitrate are `null` because Protect did not provide them |
| `observedPairedStream` | FFprobe sample of the original Protect shared relay | Codec, pixels, estimated frames/s, estimated kbit/s, sample duration | `null` until the paired relay can be sampled |
| `declared` | ONVIF VideoEncoderConfiguration for the selected Profile, or Protect declaration when following Protect | Pixels, frames/s, kbit/s | Unknown component remains `null` |
| `observed` | FFprobe measurements for the selected Profile, or paired shared relay when following Protect | Codec, pixels, estimated frames/s, estimated kbit/s, sample duration | `null` before measurement |
| `observedAt` | Most recent profile refresh time that produced these observations | RFC 3339 UTC | `null` before a completed refresh |
| `profileDiscoveryStatus` | ONVIF refresh lifecycle | `not_requested`, `discovering`, `ready`, `partial`, `no_verified_profiles`, `unavailable` | `ready` means discovery and listed probes completed; it does not mean every Profile is playable |
| `profileDiscoveryTimestamp` | Completion time of the most recent ONVIF refresh | RFC 3339 UTC | `null` before completion |
| `availableProfiles[]` | Same-source ONVIF Media Profiles | See per-profile fields below | Empty list means no Profile passed source binding; it is not proof the camera has no other Profiles |
| `availableProfiles[].profileId` | SHA-256-derived opaque ID bound to `deviceId`, `SourceToken` and Profile token | Stable string | `null` if a verified source binding is unavailable |
| `availableProfiles[].status` | Discovery/playback/view status | `discovered`, `source_matched`, `playable`, `not_observed`, `incompatible` or `failed` | `playable` alone is insufficient: `viewCompatible` must also be `true` |
| `availableProfiles[].discovered` / `sourceMatched` / `playable` | Separate progress flags | Boolean | Discovery is never equated with playability |
| `availableProfiles[].selected` / `active` | Requested selection and current analyzer use | Boolean | `selected` may be true while `active` is false during startup or failure |
| `availableProfiles[].declared` | ONVIF codec, dimensions, FPS, bitrate and audio capability | Pixels, frames/s, kbit/s | Unknown declaration component is `null` |
| `availableProfiles[].observed` | FFprobe measurements from that Profile's RTSP URI | Codec, pixels, estimated frames/s and kbit/s | `null` when media was not observed |
| `availableProfiles[].observedAt` | Refresh time for the profile measurement | RFC 3339 UTC | `null` when not measured |
| `availableProfiles[].playback` | Probe transport, media-packet, keyframe, decoded-frame and safe reason results | Counts and booleans | Does not contain raw FFmpeg output or URI |
| `inputResolution` | Measured input dimensions from the active mode's recent FFprobe result | Pixels | `null` until measured |
| `analysisResolution` | Dimensions parsed from the actual JPEG frame emitted to the detector | Pixels | `null` until a detector frame is read |
| `analysisResolutionMeasuredAt` | Time the observed detector-frame dimensions last changed | RFC 3339 UTC | `null` until observed |
| `analysisMaxWidth` | Per-camera maximum analysis width, or the existing global default | Pixels | This is a configuration cap, not the actual frame width |
| `analysisFpsTarget` | Per-camera target sampling rate, or the existing global default | Frames/s | Configuration value |
| `analysisFpsObserved` | Frames delivered to analysis over the rolling observation window | Frames/s | `null` until at least two frame timestamps exist |
| `analysisFpsWindowSeconds` | Rolling window for observed analysis FPS | Seconds | Current value `60` |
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

`analysisStream` and these fields are implemented in Keystone's `GET /api/status`. Event-clock equivalence, image-registration across different crops or rotations, real-camera Profile availability, and HardwareStatus Client ingestion are not yet field-qualified. Current selection rejects Profiles without a proven matching source and view. A real test camera and isolated Protect target are required for field qualification.
