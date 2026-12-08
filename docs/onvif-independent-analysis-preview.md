# ONVIF Independent Analysis Preview: Implementation Status

This document records implementation and qualification separately. Code presence does not mean that an ONVIF camera, Protect pairing, event timeline, GPU backend or published image has passed field qualification.

## Implemented in the independent branch

- ONVIF GetServices/GetCapabilities, GetProfiles and GetStreamUri discovery uses the paired Protect RTSP endpoint and credentials. ONVIF media endpoints are rewritten to the paired host, accepted ports are constrained, HTTP redirects are disabled, and RTSP URI credentials supplied by ONVIF are rejected.
- Profiles are included only when a stream URI matches the paired Protect stream path and a unique matching `VideoSourceConfiguration.SourceToken` is present. This prevents listing another source from a multi-channel NVR as an analysis choice.
- FFprobe and FFmpeg playback checks report declaration and observation separately. A Profile is selectable only after a decoded frame is observed and the source/view checks pass. Probe time, output, concurrency and per-camera refresh frequency are bounded.
- Per-camera mode defaults to Follow Protect paired stream. A validated Profile can use a dedicated reader. The paired `cam.stream_url`, Protect relay, output channels, preview and recording path are not reassigned.
- Profile choice and per-camera analysis FPS/maximum width are stored in a private local JSON file. Startup blocks a saved non-default choice until its pairing, source tokens, playability and view compatibility have been revalidated.
- Candidate readers are sampled before switching. Concurrent changes supersede stale candidates; failed candidates are stopped and the active input is retained. The analyzer does not silently move back to a higher-load stream.
- The Dashboard exposes declaration, measurements, discovery and playback states, reader state, settings and management login. Read-only APIs remain compatible. Mutating endpoints require a configured password, HTTPS, same-origin checks, a session cookie and a CSRF token. The Dashboard IP allowlist is not treated as authentication.
- A nested `analysisStream` schema v1 is present in `GET /api/status`; its field definitions are in [hardwarestatus-api-contract.md](hardwarestatus-api-contract.md).
- GitHub Actions definitions cover Python/Ruff, Dashboard checks, synthetic-browser smoke, AIO image verification, exact-commit baseline comparison and gated GHCR publication. Qualification records are valid only for their exact source SHA. The GHCR workflow refuses an existing immutable commit tag and moves `:preview` only after digest validation.
- A manual, digest-pinned Preview Compose and operating instructions are in [deploy/preview/README.md](../deploy/preview/README.md).

## Implemented with qualification limits

- RTSP redirect diagnostics are watched and the FFmpeg child process is terminated if a redirect is reported. This is process-level detection, not an operating-system egress sandbox; a redirected connection could begin before the watcher stops the process.
- The media locator contains the credential inherited from Protect's paired RTSP URI when passed to FFprobe/FFmpeg. It is not returned in API data or logs, but same-UID or privileged processes can inspect the argument vector. The Preview host must not run untrusted local workloads.
- A candidate view is accepted only if its source token matches and its aspect ratio matches the paired measurement, with matching source-configuration token or matching declared crop/orientation/mirror bounds. This conservative check does not prove optical calibration or event-coordinate equivalence on a real camera.
- Switching resets tracker geometry while retaining event history. Protect camera identity is retained. The existing event clock is used, but timestamp alignment between independent RTSP sessions has not been field-qualified.
- Person, vehicle, animal, package, license-plate and loitering behavior continues through the existing analyzer/tracker path. No physical camera event, region, snapshot or AI Key result has been qualified with a selected secondary Profile.
- The UI browser test uses a synthetic in-memory fixture. Its output and screenshot are not evidence of a discovered or playable camera Profile.

## Not yet qualified or completed

- A passing Actions result for one SHA does not qualify a later branch head. Check the Python suite, Ruff, frontend checks, browser run, AIO image build and baseline comparison for the exact source SHA before publication.
- No image has been published to GHCR. There is no image digest, CI run ID or Publisher run ID yet.
- No Preview container has been started. The Compose file is prepared for manual import and requires the owner to create isolated networks, set a unique Preview IP and supply an approved test target.
- The prior report of two same-source Profiles and a paired URI match is user-provided evidence. It has not been independently re-run or stored in this repository; the secondary stream remains unqualified unless a new bounded probe reports successful negotiation, packets, keyframe and decode.
- Hardware decode/VA-API/OpenVINO, sustained performance, all event types, crop/FOV mapping, timestamp synchronization, reconnect behavior under a real camera, and isolated Protect recording behavior require qualification on the future Intel AI host and an isolated Protect target.

## Safety boundary

The independent branch has been pushed to the personal Fork. The implementation and preparation work does not alter the RS820+ STABLE container, production Keystone data, Protect, NVR, cameras, Lucky or production networks. No GHCR image has been published, the Preview has not been deployed, and no upstream pull request has been submitted.
