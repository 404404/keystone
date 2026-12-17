# ONVIF Profile Preview Qualification

Audit date: 2026-12-08

This is the historical Phase 1 audit. Some security findings and workflow statements below were
resolved or superseded later. The current feature status is in [Preview implementation status](onvif-independent-analysis-preview.md), the camera-management design is in [Independent analysis and camera management](independent-analysis-camera-management.md), and the current Linux AMD64 gate is in [Linux AMD64 Preview Qualification](preview-linux-amd64-qualification.md).

## Frozen source and remote state

| Item | Value |
|---|---|
| Frozen Phase 1 branch | codex/onvif-profile-readonly |
| Frozen Phase 1 commit | cf54613ff943c096d8d999a02c277f5fc8da673b |
| Parent / upstream main at audit | 6ebdb322f4e32b20f77bed5a690a3884baf63698 |
| Release tag v0.1.11 | 714708de48aff328ab8c4706e5e2c11ace8779ac |
| Follow-up preparation branch | codex/onvif-preview-actions |
| Remote push / upstream PR | Not done |

The Phase 1 commit is exactly one commit above upstream main. The only upstream main change since v0.1.11 is commit 6ebdb32, PR #323, which updates README attribution and press coverage. The fork's remote main currently matches upstream main, but does not contain cf54613. Therefore no GitHub Actions result or Preview artifact exists yet.

## Upstream PR dependency and status

| PR | Current status | Relevance |
|---|---|---|
| [#230](https://github.com/seeARMS/keystone/pull/230) | Merged | Required shared paired-stream reader and local FLV fan-out foundation. Phase 1 preserves this path. |
| [#236](https://github.com/seeARMS/keystone/pull/236) | Open, changes requested; head 613f71b2dbbe10868a8767997f4715d70814a515 | Changes Protect video2/video3 output routing, not analyzer input selection. Latest maintainer review still reports route update races, unsafe digest forwarding, valid RTSP authentication response handling, WS-Discovery correlation/source checks, relay startup/fallback, and multi-input source/audio cases. Do not adopt the open branch wholesale. |
| [#127](https://github.com/seeARMS/keystone/pull/127) | Open, changes requested; head dacbe9d91f61546b745e13f71ee4ffa7efdbb5d6 | ONVIF camera-motion events and event timing, not per-camera profile selection. Its auth and endpoint handling are references only; latest review lists event timing, stale notifications, and listener lifecycle gaps. |
| [#238](https://github.com/seeARMS/keystone/pull/238) | Draft and open; head 6b0f9585f01bf91c0ff7637b49e43c5f00f6ed8b | Higher-resolution face retry on the paired source frame; unrelated. |

Phase 1 reuses the current-main ONVIF SOAP implementation in onvif_substream.py. It does not cherry-pick any open PR.

## Current stream paths and Phase 1 behavior

- Protect's OnvifStreamControl records the paired RTSP URL and declared width, height, frame rate, and audio state. cam.stream_url continues to mean this Protect-paired input.
- Protect video1/video2/video3 are output destinations. Existing ONVIF substream handling can route Protect outputs; it is distinct from an analyzer input.
- FlvStreamRelay remains the shared upstream paired-stream reader. _local_flv_relay and _analyze_camera_loop continue to use its local FLV fan-out when available.
- _camera_clocks and paired-frame snapshots stay on the paired relay. Event identity stays on the same Protect deviceId.
- Dashboard refresh discovers ONVIF profiles and probes their streams for display only. It does not select a profile, persist settings, edit cam.stream_url, change Protect output routes, change the analyzer reader, or re-adopt a device.
- ONVIF-declared codec, resolution, frame rate, bitrate, audio availability, profile token and source token are separate from finite FFprobe observations. The observed frame rate and bitrate are packet-sample estimates. Audio availability is declared from the ONVIF profile; Phase 1 does not measure an actual audio bitstream.

### Security and operational qualification

| Check | Finding |
|---|---|
| Dashboard configuration writes | None are added. POST /api/onvif/profiles/refresh accepts only a currently paired deviceId; it cannot accept a URL. |
| Dashboard authentication | The status Dashboard has no login. web.allowed_clients is a source-IP filter and defaults to an empty list, which permits all reachable clients. Keep Phase 1 on a restricted network. Phase 2 writes require a separate authenticated, authorized and CSRF-protected management boundary. |
| Camera/source binding | Discovery uses the current paired RTSP host, credentials and URI. A profile is listed only when its returned stream URI maps to the paired URI and the matched profiles yield one unique VideoSourceConfiguration.SourceToken. Profiles with missing or ambiguous source tokens are excluded. This proves a metadata binding, not a cryptographic physical-camera identity; GetDeviceInformation is not used. |
| ONVIF authentication | Reuses current-main HTTP Digest and WS-Security UsernameToken Digest logic. No HTTP Basic password is sent. The real TP-Link authority failure has not been resolved in this audit; no live credentials were supplied for a new attempt. |
| HTTP endpoint and redirects | ONVIF service endpoints are normalized to the paired host/scheme and SOAP redirects are disabled. A credentialed FFprobe RTSP request can still follow a camera RTSP redirect; the RTSP probe path does not yet enforce an origin guard. |
| Request limits | SOAP response body is capped at 512 KiB, profile count at 24, individual SOAP requests use short timeouts, candidate FFprobe runs for at most five seconds, and at most two candidate probes run per camera refresh. |
| Cross-camera workload | A lock serializes refreshes for one camera. There is no service-wide refresh semaphore or request rate limit, so refreshes across many cameras can run concurrently. |
| Secret handling | Profile RTSP URIs are excluded from status JSON and dataclass repr; app logs record camera ID and exception class only. The candidate FFprobe URI is passed in the child process argument vector and may be visible to privileged or same-UID process inspection. This is a remaining secret-exposure surface even though it is not emitted by the Dashboard or app logs. |
| Pairing and analyzer lifecycle | A refresh snapshots the camera object, pairing generation and stream URL, serializes per camera, and discards the result if the generation changed. It uses the existing relay for the paired sample and does not touch relay sinks, camera clocks, snapshots, or the analysis task. |

### Dashboard and API data

The existing Dashboard exposes:

| Endpoint | Data |
|---|---|
| GET /api/status | Service/hardware status and current camera state. AI Port camera rows include deviceId, name, Protect-declared dimensions/FPS, stream/channel relay state, bytesSent, substream status, analyzed-frame count, analyzer lag/stall, enabled detection types, event counters, audio/face/LPR/package status, and hardware acceleration fields. |
| GET /api/events | Recent event summaries and object/event metadata. |
| GET /api/activity | Recent activity items. |
| GET /api/history | Optional persisted event/activity history when HistoryStore is configured. |
| GET /metrics | Prometheus-formatted counters and gauges derived from status. |
| GET /healthz | Liveness only. |
| POST /api/onvif/profiles/refresh | Phase 1 branch only. Accepts JSON with a paired deviceId, triggers read-only ONVIF discovery and bounded probes, and returns only success/conflict status. |

Phase 1 adds pairedCameras[].profileDiscovery with status, lastRefresh, Protect-declared data, observed paired data and same-source profile declarations/observations. It does not include a stream URL, password or authentication credential. AI Port's separate /api/1.1/status, /api/1.2/status, /api/info and /api/1.1|1.2/info endpoints report virtual-device/adoption status; /login and /manage serve Protect management behavior and are not the Dashboard API.

For an external collector, attach it to the same user-defined management bridge as Keystone and call the management interface on TCP 8088, or use a service DNS name on that shared network. A caller on a different Docker network needs an explicit shared network or a routed/reverse-proxy path. Docker DNS will not resolve across unrelated networks. The current production topology is the later user-confirmed two-network deployment; its private addresses and local names are intentionally not stored in tracked documentation. Lucky has already been confirmed by the user and no change is needed there.

## Test qualification status

The prior local full-suite runs were not all green. The latest recorded non-root full run had 3,567 passed, 25 skipped and two FLV/FFmpeg timing failures. Isolating those two tests afterward yielded two passes, which indicates timing sensitivity but does not establish an upstream-only flake. Earlier full runs failed different root/permission or runtime-timing tests. The raw logs and complete runner environment for those historical runs were not retained, so they cannot be treated as reproducible evidence. No assertion, timeout, or test was changed to force a pass.

The comparison itself has not run. phase1-baseline-qualification.yml is prepared to execute the full Python suite against unmodified upstream main and cf54613 on the same ubuntu-24.04 runner, then rerun the two named timer cases individually. It records both revisions, runner details, FFmpeg version, full logs and isolated-test logs as an artifact. The previous local oxlint run ended with exit 132 (Illegal instruction) on an Intel Atom C3538; that was a host instruction-set failure, not an oxlint diagnostic, and only a summary note remains rather than the raw log. The Dashboard CI runner is pinned to ubuntu-24.04 and records lscpu; it checks for AVX2 before oxlint. GitHub Actions has not run because cf54613 is absent from the fork remote and pushing is outside this task.

## Phase 1 Preview packaging

The repository's AIO image is built from docker/Dockerfile.aio, not the root Dockerfile. The new manual GitHub Actions Preview workflow runs the complete CI against the frozen Phase 1 SHA, builds only linux/amd64 from that same SHA after CI passes, checks OCI revision/architecture, embedded Dashboard, Python imports, entrypoint, and config parsing, then uploads a Docker image archive plus an isolated Compose template. It never publishes to GHCR. The workflow has not run because the frozen SHA is not on the fork remote and remote pushes are explicitly out of scope. Therefore no image archive or digest exists yet. The Compose file requires separate networks, a free Preview IP, a distinct data directory, and an explicit manual deployment; no service was started.

## Phase 2–4 implementation plan

### Phase 2: select a per-camera Analysis Profile

1. Keep Follow Protect paired stream as the default and preserve cam.stream_url semantics.
2. Persist only the Protect device identity, ONVIF profile token, bound SourceToken, and pairing generation metadata. Re-discover and verify the binding after restart and re-pair; do not persist the credential-bearing stream URI.
3. Add per-camera detect_fps and analyze_max_width controls with the existing global settings as defaults.
4. Add a management API with login/session or equivalent strong authentication, per-device authorization, CSRF protection, rate limits, safe audit events and no credentials in responses. Do not expose configuration writes through the current status Dashboard.
5. Show measured codec/resolution/FPS and declared bitrate distinctly. Do not accept arbitrary RTSP URL text.

### Phase 3: independent analysis reader

1. When selected source equals the paired source, continue using the shared relay.
2. For a different profile, create an analyzer-only reader with its own bounded FLV fan-out. The analyzer must not read the shared main-stream pipe after its URL changes.
3. Probe the candidate and verify a usable video frame before an atomic switch. Retain the prior valid analysis reader on candidate failure and report a safe reason.
4. Serialize changes per camera and bind work to pairing generation. Cancel probes and child processes on re-pair/unpair, stale selection, cancellation and shutdown.
5. Do not silently fall back to the higher-load paired stream after a user-selected low stream fails. Require explicit retry or a clearly surfaced policy.
6. Leave Protect video1/video2/video3, original relay source, channel negotiation, snapshots and device identity untouched.

### Phase 4: event and recording consistency

1. Compare VideoSourceConfiguration.SourceToken, crop, field of view, rotation/mirror, aspect ratio and active pixels. Reject profiles whose view cannot be mapped.
2. Verify all six event types: person, vehicle, animal, package, license plate and loitering.
3. Verify detector boxes, tracking, zones/lines, snapshots and normalized coordinates after profile changes.
4. Keep event timestamps on the Protect recording clock and reject stale frames after reader switches. Preserve the original Protect camera identity on every event.
5. Test re-pair, concurrent selection, failed candidate rollback, restart, process cancellation and reader teardown.

## HardwareStatus API field contract proposal

Keep current API responses compatible and add fields under an explicit camera stream-analysis object. Use null for unknown values; do not substitute the ONVIF declaration for an unobserved measurement. All timestamps are RFC 3339 UTC. Never expose stream URLs, credentials, password values, RTSP auth material or camera authentication tokens. The ONVIF profile token is a media selector, not an authentication token; the public status API should expose an opaque profileId instead.

| Field | Source and meaning | Unit / time basis | Unknown semantics | Type |
|---|---|---|---|---|
| deviceId | Existing Protect camera identity in the pairing state | Stable string for the active pairing generation | null when unpaired | Observed identity |
| declaredStream | Protect OnvifStreamControl dimensions/FPS/audio; encoder and bitrate are unknown unless Protect declares them | pixels, frames/s, audio boolean; sampled at pair/update time | null per unavailable component | Declared input metadata |
| observedPairedStream | FFprobe sample from shared paired FLV relay | codec, pixels, packet-estimated frames/s and kbit/s; include sampleSeconds and measuredAt | null when relay/probe is unavailable | Measured |
| availableProfiles | Same-SourceToken ONVIF options, split into declared and observed parts | per-profile fields; discovery timestamp applies to catalog | empty list means no verified option; null measurement means not observed | Discovered + measured |
| selectedAnalysisProfile | Persisted choice; opaque ID or follow_protect_paired_stream | Configuration revision time | default to follow_protect_paired_stream | Configuration |
| activeAnalysisStream | Effective source enum and optional opaque profileId | state transition timestamp | unknown while switching; unavailable on error | Runtime state |
| analysisResolution | FFprobe dimensions from active analysis reader | width/height pixels; measuredAt | null until an active frame is observed | Measured |
| analysisFpsTarget | Per-camera configured detect_fps | frames/s; configUpdatedAt | inherit existing global value | Configuration |
| analysisFpsObserved | Processed frames divided by a documented rolling window | frames/s over windowSeconds; measuredAt | null before enough samples | Measured |
| decoderBackend | Active FFmpeg decode path | enum: software, vaapi, videotoolbox, other, unknown; measuredAt | unknown if FFmpeg cannot report it | Runtime observation |
| inferenceProvider | Provider actually selected for the active detector model | provider enum; measuredAt | unknown until model session initializes | Runtime observation |
| analysisLag | Active analysis frame time minus paired recording time | milliseconds; measuredAt | null until both clocks are calibrated | Measured |
| frameCount | Frames consumed by the active analysis reader | count since pairing generation; include generationStartedAt | null before reader starts | Counter |
| detectionCount | Detector outputs accepted into Keystone's camera pipeline | count since pairing generation; include generationStartedAt | null before analyzer starts | Counter |
| streamMismatch | Comparison between declared and observed paired values | structured fields for codec/resolution/FPS/bitrate and mismatch reason | null when required observations are missing | Derived observation |
| profileDiscoveryStatus | Existing safe state vocabulary: not_requested, discovering, ready, partial, no_verified_profiles, unavailable | status transition time | not_requested before first attempt | Runtime state |
| profileDiscoveryTimestamp | Completion timestamp of last ONVIF refresh | RFC 3339 UTC | null before first completed attempt | Observed time |

The actual Phase 1 Dashboard field is currently named profileDiscovery and uses profile token values for the local UI. Before exposing a stable external HardwareStatus API, version the new object, avoid changing existing fields, and keep profile selection identifiers opaque.

## Current deliverable state

- Implemented and frozen: Phase 1 ONVIF discovery, same-source filtering, bounded metadata display, Dashboard refresh action, and separation from the existing analyzer/Protect relay path.
- Prepared but not executed: GitHub Actions baseline comparison, manual AIO Preview image build/export, static image checks, preview Compose, and read-only ONVIF field tool.
- Not qualified: a full green baseline comparison, a GitHub Actions run, a built Preview image/digest, a real TP-Link profile response, a normal 2560×1440 camera check, and an ultra-wide camera check.
- Design only: Phase 2 profile selection, Phase 3 independent analyzer reader and switching, Phase 4 event/coordinate/timestamp validation, and external HardwareStatus API implementation.
- Not changed: production image/container/configuration, networks, Lucky, Protect, NVR, DSM, and camera settings.
