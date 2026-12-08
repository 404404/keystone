# ONVIF analysis profile discovery and design

Audit date: 2026-12-08

## Implementation status

This branch implements on-demand, read-only ONVIF profile discovery and a Dashboard view for paired AI Port cameras. Discovery uses the paired RTSP endpoint to query ONVIF Media services, retrieves each profile's stream URI, and only lists profiles whose `VideoSourceConfiguration.SourceToken` matches the unique profile mapped to the paired URI. Credentials and RTSP URIs are used only by the internal ONVIF/probe path and are excluded from status responses and application logs.

The paired stream is sampled for a bounded interval with `ffprobe` from the existing local FLV relay subscription. This avoids opening a second reader for the paired RTSP stream. Other verified same-source profiles are probed on explicit refresh with `ffprobe`, with at most two temporary readers active and a bounded probe budget. ONVIF-declared parameters are shown separately from measured codec, resolution, packet-derived frame rate, and bitrate; profiles that time out or exceed the probe budget remain labelled `Not observed`.

Discovery and temporary probes start only when a Dashboard user presses **Refresh profiles**. They do not select a profile, alter `cam.stream_url`, reconfigure a Protect channel, change the analyzer input, or persist profile data. Secret URLs are excluded from Dashboard responses, application logs, and test output. No physical camera was available to this checkout, so the Dashboard has not been populated with real camera results. Fixtures in unit tests are synthetic protocol responses only.

## Source baseline

- User fork: `404404/keystone`, `main` at `6ebdb322f4e32b20f77bed5a690a3884baf63698`.
- Upstream: `seeARMS/keystone`, `main` at the same commit when fetched on 2026-12-08.
- Latest formal release at audit time: [v0.1.11](https://github.com/seeARMS/keystone/releases/tag/v0.1.11). The production v0.1.10 container's Docker network metadata was read only; its config, camera, and Protect stream data were not accessed.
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
| [#236](https://github.com/seeARMS/keystone/pull/236) | Open, changes requested; head `613f71b2dbbe10868a8767997f4715d70814a515` | Routes Protect Medium/Low destinations to ONVIF substreams. It is not analysis-source selection. The PR was rebased on #230 and also uses ONVIF/source matching from #127. | Latest review blocks on channel reconfiguration races, camera/source credential boundaries, RTSP redirect handling, profile relay startup/fallback, and multi-source-token ambiguity. The reviewer also calls out UI clock stability. Do not merge or copy the branch wholesale. |
| [#127](https://github.com/seeARMS/keystone/pull/127) | Open, changes requested; head `dacbe9d91f61546b745e13f71ee4ffa7efdbb5d6` | ONVIF camera-motion events and event-time intervals; useful as a reference for endpoint validation and ONVIF auth, but it does not provide the analysis-profile selection feature. | Maintainer asks for opt-in default, takeover only on a real motion-true event, fallback when subscriptions are unavailable, package follow-up scheduling, stale-event protection, and reliable teardown. Latest review also identifies clock and listener lifecycle cases. |
| [#238](https://github.com/seeARMS/keystone/pull/238) | Draft, open; head `6b0f9585f01bf91c0ff7637b49e43c5f00f6ed8b` | Higher-resolution face retry on the paired source frame; unrelated to ONVIF profile selection. | No submitted review at audit time. |

The new code reuses the merged mainline SOAP/auth helpers and adds strict source-token matching for the catalog. It does not merge or depend on an open PR branch.

## Dashboard and API

The status Dashboard serves `GET /api/status`, `/api/events`, `/api/activity`, optional `/api/history`, `/healthz`, and `/metrics`. Unless `web.allowed_clients` is configured, Dashboard routes have no login. The status document already includes service health, camera identity/name, Protect channel relay state, declared dimensions/frame rate, detection settings, and counters; it does not return the paired RTSP URL or credentials. AI Port's separate `/api/1.1|1.2/status` and `/info` routes return a small virtual-device identity/adoption summary; `/login` and `/manage` are the management endpoints.

This branch adds `POST /api/onvif/profiles/refresh`, which accepts only a paired `deviceId` as JSON. It cannot accept a URL or write configuration. Dashboard `web.allowed_clients` still applies. Phase 2 must not add profile-selection writes to this unauthenticated read-only service; it needs a separate authenticated management boundary, authorization checks, and CSRF protection.

## Test scope

Phase 1 tests use local fake ONVIF responses and mocked FFprobe output. They cover profile metadata parsing, Digest-authenticated discovery, same-`SourceToken` filtering, bounded probe parsing, paired analyzer-input preservation, and API rejection of arbitrary URLs plus status redaction. No test fixture represents a real camera result.

Before selection ships, add and pass the remaining release gates: restart and pairing-generation restoration/races; candidate failure rollback; proof that switching only changes analyzer input while Protect relay and recording stay fixed; timestamp, normalized-box, region, and event-identity checks across all six requested event classes; authenticated and CSRF-protected profile writes; and the full Python/frontend checks plus embedded-bundle verification. These are not claimed as implemented in this phase.

## External container access

The primary repository `docker-compose.yml` uses `network_mode: host`, while the optional `docker-compose.aiport.yml` defines macvlan. Read-only Docker metadata inspection shows the production container attached to `macvlan_net` on a private `/24` subnet, with no published Docker ports. The concrete production addresses are intentionally omitted from this tracked report. I did not inspect its Keystone config, so its effective Dashboard bind address is unknown. The source default is `web.bind_host: 127.0.0.1` and `allowed_clients: []` (no client allowlist).

For a caller on the same macvlan network or reachable LAN, use `http://<keystone-macvlan-ip>:8088/api/status` after confirming the production config binds the Dashboard to that address or `0.0.0.0`. Add the caller's exact address/CIDR to `web.allowed_clients`; the Dashboard has no login, and an empty allowlist permits every client that can reach the listener. A caller on a Docker bridge network must have a route to the macvlan address; if it does not, attach that caller to the same macvlan network or put a restricted reverse proxy on a reachable network. Do not rely on Docker DNS across separate networks.

The Docker host normally cannot reach a macvlan child directly without a host-side macvlan interface. No network setting was changed.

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

After the branch commit and CI pass, build from this checkout with the repository root `Dockerfile` (the Keystone AIO image), tag it with the branch commit SHA, and keep it local or in a private preview registry. Run it only as a separate preview project with an isolated state directory, dedicated ports/IP, and a non-production Protect test target. Verify the bundled Dashboard through `/api/status` and confirm the deployed bundle matches `web/` build output. Do not reuse production state, tag the image `latest`, or replace the production v0.1.10 image.
