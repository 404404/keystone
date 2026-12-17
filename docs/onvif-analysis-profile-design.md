# ONVIF analysis profile discovery and design

Audit date: 2026-12-08

> Historical Phase 0/1 audit. Sections below record the source and findings at that audit date; later fixes and camera-management implementation are tracked in [Independent analysis and camera management](independent-analysis-camera-management.md) and [Preview implementation status](onvif-independent-analysis-preview.md). Do not use the Phase 1 plan sections below as current implementation status.

## Implementation status

This branch implements on-demand, read-only ONVIF profile discovery and a Dashboard view for paired AI Port cameras. Discovery uses the paired RTSP endpoint to query ONVIF Media services, retrieves each profile's stream URI, and only lists profiles whose `VideoSourceConfiguration.SourceToken` matches the unique profile mapped to the paired URI. Credentials and RTSP URIs are used only by the internal ONVIF/probe path and are excluded from status responses and application logs.

The paired stream is sampled for a bounded interval with `ffprobe` from the existing local FLV relay subscription. This avoids opening a second reader for the paired RTSP stream. Other verified same-source profiles are probed on explicit refresh with `ffprobe`, with at most two temporary readers active and a bounded probe budget. ONVIF-declared parameters are shown separately from measured codec, resolution, packet-derived frame rate, and bitrate; profiles that time out or exceed the probe budget remain labelled `Not observed`.

Discovery and temporary probes start only when a Dashboard user presses **Refresh profiles**. They do not select a profile, alter `cam.stream_url`, reconfigure a Protect channel, change the analyzer input, or persist profile data. Secret URLs are excluded from Dashboard responses, application logs, and test output. Unit-test fixtures remain synthetic. No successful physical-camera profile discovery is qualified in this checkout; the earlier TP-Link `GetProfiles` attempt returned an authority failure, and no new credentialed request was made in this turn.

## Source baseline

- User fork: `404404/keystone`, `main` at `6ebdb322f4e32b20f77bed5a690a3884baf63698`; the frozen Phase 1 branch commit is `cf54613ff943c096d8d999a02c277f5fc8da673b`, one commit above that baseline.
- Upstream: `seeARMS/keystone`, `main` at the same commit when fetched on 2026-12-08.
- Latest formal release at audit time: [v0.1.11](https://github.com/seeARMS/keystone/releases/tag/v0.1.11), commit `714708de48aff328ab8c4706e5e2c11ace8779ac`. Upstream main is one commit ahead of that tag (`#323`, README attribution and press coverage); the Phase 1 commit is based on current main. The Phase 1 SHA is not yet present in the fork's remote repository, so GitHub Actions has not run for it.
- Production topology in the earlier read-only snapshot is stale. The current topology is the later user-confirmed two-network deployment; private addresses and local network details are not copied into tracked documentation. No production config or network was changed in this audit.
- Repository instructions: root `AGENTS.md` requires a branch, `ruff check src tests`, `pytest -q`, and a Dashboard rebuild plus `typecheck`, `lint`, and `test` when `web/` changes. `CONTRIBUTING.md` documents Python 3.12/3.13 and Node 24.

### Existing stream paths

- `OnvifStreamControl` records Protect's paired URL and declared width, height, frame rate, and audio state in `PairedCameraState`. That URL is `cam.stream_url`.
- Protect's `video1`, `video2`, and `video3` are output destinations. The main relay serves `video1`; the existing optional substream path can route `video2` and `video3` to another ONVIF profile. That routing is a Protect output feature, not an AI analyzer setting.
- `FlvStreamRelay` is the shared upstream reader. `_local_flv_relay()` returns its bounded local FLV fan-out for H.264. The analyzer subscribes there in `_analyze_camera_loop()` and falls back to `cam.stream_url` when the relay cannot provide compatible AVC.
- `_camera_clocks()` reads the paired relay clock. Snapshot capture prefers the same shared reader's keyframe and falls back to the paired RTSP URL. Event payloads retain the paired Protect device ID.
- Therefore, changing only an FFmpeg command URL would be incorrect: a relay-backed analyzer would still receive the shared main stream through `pipe:0`.

The current main has an ONVIF SOAP client in `src/keystone/onvif_substream.py`, including `GetServices`, `GetCapabilities` fallback, `GetProfiles`, `GetStreamUri`, HTTP Digest, and WS-Security UsernameToken Digest. It was written for Protect Medium/Low stream routing. Main has no independent analyzer source setting and no Dashboard profile discovery API.

## Related pull requests

| PR | State and head at audit | Scope and dependency | Maintainer feedback |
|---|---|---|---|
| [#230](https://github.com/seeARMS/keystone/pull/230) | Merged; head `fb4415fe97814d822dabd7e7e9401480930bd66e`; merge `13085d5e9d7c0932cd48736386ea758aa9daf7f5` | Consolidates paired RTSP ingest and local FLV fan-out for Protect channels, analyzer, audio, snapshots, and clock calibration. This is the required baseline for future alternate analysis inputs. | Merged after tests for one upstream RTSP session and lifecycle recovery. |
| [#236](https://github.com/seeARMS/keystone/pull/236) | Open, changes requested; head `613f71b2dbbe10868a8767997f4715d70814a515` | Routes Protect Medium/Low destinations to ONVIF substreams. It is not analysis-source selection. The PR was rebased on #230 and also uses ONVIF/source matching from #127. | Latest maintainer review still blocks on stale channel updates, unsafe RTSP digest forwarding, valid RTSP authentication challenge handling, WS-Discovery reply validation, profile relay startup/fallback, and multi-input source/audio metadata. Earlier review also documented source-token, redirect, reconfiguration, and event-clock failures. Do not merge or copy the branch wholesale. |
| [#127](https://github.com/seeARMS/keystone/pull/127) | Open, changes requested; head `dacbe9d91f61546b745e13f71ee4ffa7efdbb5d6` | ONVIF camera-motion events and event-time intervals; useful as a reference for endpoint validation and ONVIF auth, but it does not provide the analysis-profile selection feature. | Latest review still requests preserving frame-mode timing, keeping analysis active while alarm state is unknown, rejecting stale event clears, safe unpair persistence, and teardown after listener failures. |
| [#238](https://github.com/seeARMS/keystone/pull/238) | Draft, open; head `6b0f9585f01bf91c0ff7637b49e43c5f00f6ed8b` | Higher-resolution face retry on the paired source frame; unrelated to ONVIF profile selection. | No submitted review at audit time. |

The new code reuses the merged mainline SOAP/auth helpers and adds strict source-token matching for the catalog. It does not merge or depend on an open PR branch.

## Dashboard and API

The status Dashboard serves `GET /api/status`, `/api/events`, `/api/activity`, optional `/api/history`, `/healthz`, and `/metrics`. Unless `web.allowed_clients` is configured, Dashboard routes have no login. The status document already includes service health, camera identity/name, Protect channel relay state, declared dimensions/frame rate, detection settings, and counters; it does not return the paired RTSP URL or credentials. AI Port's separate `/api/1.1|1.2/status` and `/info` routes return a small virtual-device identity/adoption summary; `/login` and `/manage` are management endpoints.

This branch adds `POST /api/onvif/profiles/refresh`, which accepts only a paired `deviceId` as JSON. It cannot accept a URL or write configuration. Dashboard `web.allowed_clients` still applies. Phase 2 must not add profile-selection writes to this unauthenticated read-only service; it needs a separate authenticated management boundary, authorization checks, and CSRF protection. This route is a stateful camera-read action and has no global rate limit; the current per-camera lock serializes requests for one camera but allows independent cameras to refresh concurrently.

## Test scope

Phase 1 tests use local fake ONVIF responses and mocked FFprobe output. They cover profile metadata parsing, Digest-authenticated discovery, same-`SourceToken` filtering, bounded probe parsing, paired analyzer-input preservation, and API rejection of arbitrary URLs plus status redaction. No test fixture represents a real camera result.

Before selection ships, add and pass the remaining release gates: restart and pairing-generation restoration/races; candidate failure rollback; proof that switching only changes analyzer input while Protect relay and recording stay fixed; timestamp, normalized-box, region, and event-identity checks across all six requested event classes; authenticated and CSRF-protected profile writes; and the full Python/frontend checks plus embedded-bundle verification. These are not claimed as implemented in this phase.

## External container access

The previous single-macvlan snapshot is superseded by the user's current two-network deployment: Keystone has a camera-facing macvlan address and a separate management-bridge address. No production network setting was changed. For another container, attach the caller to the already-existing management bridge and query the management address on TCP 8088, or use a service/container DNS name when both containers share that user-defined network. Docker DNS does not cross separate networks. A caller on the camera-facing LAN can use the macvlan address if the listener is bound there and routing permits it.

The source default remains `web.bind_host: 127.0.0.1`, which is not reachable from a peer container. Bind the Dashboard to the management interface or `0.0.0.0` in the deployment configuration, then constrain `web.allowed_clients` to the actual caller. An empty allowlist means any client that can reach the listener is accepted; this is IP filtering, not user authentication. The existing Lucky route has been verified by the user and was left unchanged.

## Phase 2 design: select a profile

1. Add a per-camera `analysis_profile` setting with default `follow_paired_stream`; never redefine `cam.stream_url`.
2. Persist the Protect device identity, profile token, and bound `SourceToken`, but not a resolved RTSP URL or credentials. Re-discover and revalidate the binding after process restart and every new pairing generation.
3. Show only same-source profiles with measured video parameters. Keep the declared bitrate labelled as a declaration. Do not offer a text field for RTSP URLs.
4. Put profile writes behind a distinct management API with authentication, per-camera authorization, CSRF protection, audit-safe logs, and no secret or URI in Dashboard responses.

## Phase 3 design: independent analysis input

Keep `cam.stream_url`, Protect channel negotiation, and `FlvStreamRelay` output sinks unchanged. When the selected source equals the paired source, continue using the shared relay. For another profile, prepare an analyzer-only reader and probe it before switching. The analyzer must read that reader's local FLV pipe, not the paired relay pipe. Keep Protect `video1`/`video2`/`video3` tied to their existing output routes.

Use per-camera operation serialization and a pairing generation token. Cancel stale discovery/probe tasks on re-pair, commit a switch only if the generation is still current, retain the old analyzer source on candidate failure, and switch without adoption. Keep event time monotonic and mapped to the paired camera's recording timeline even when a reader restarts. Secrets must never enter logs, Dashboard JSON, or command diagnostics.

## Phase 4 design: event and recording consistency

Before enabling an alternate profile, verify the same video-source token and compatible field of view, crop, rotation, mirror, aspect ratio, and active image area. A profile that cannot be mapped reliably is not selectable in v1. Preserve normalized box, zone, line-crossing, and loitering coordinates. Test person, vehicle, animal, package, license-plate, and loitering events against the same Protect identity and wall-clock timeline; reject stale-reader output after a switch.

## Preview image plan

The repository's AIO image is built from `docker/Dockerfile.aio`, not the root `Dockerfile`. The new manual GitHub Actions Preview workflow runs CI, builds only linux/amd64 from the frozen Phase 1 SHA, checks OCI revision/architecture, embedded Dashboard, Python imports, entrypoint, and config parsing, then uploads a Docker image archive plus an isolated Compose template. It never publishes to GHCR. The workflow has not run because the frozen SHA has not been pushed to the fork and remote pushes are explicitly out of scope. The Compose file requires separate networks, a free Preview IP, a distinct data directory, and an explicit manual deployment; no service was started.
