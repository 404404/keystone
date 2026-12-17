# ONVIF Independent Analysis Preview: Implementation Status

For the camera-management implementation and frozen B-group limits, see [Independent analysis and camera management](independent-analysis-camera-management.md). This document describes the earlier `5b3d7ee` Preview baseline; it is not qualification evidence for the current development branch HEAD.

This document records implementation and qualification separately. Code presence does not mean that an ONVIF camera, Protect pairing, event timeline, GPU backend or published image has passed field qualification.

## Implemented in the independent branch

- ONVIF GetServices/GetCapabilities, GetProfiles and GetStreamUri discovery uses the paired Protect RTSP endpoint and credentials. ONVIF media endpoints are rewritten to the paired host, accepted ports are constrained, HTTP redirects are disabled, and RTSP URI credentials supplied by ONVIF are rejected.
- Profiles are included only when a stream URI matches the paired Protect stream path and a unique matching `VideoSourceConfiguration.SourceToken` is present. This prevents listing another source from a multi-channel NVR as an analysis choice.
- FFprobe and FFmpeg playback checks report declaration and observation separately. A Profile is selectable only after a decoded frame is observed and the source/view checks pass. Probe time, output, concurrency and per-camera refresh frequency are bounded.
- Per-camera mode defaults to Follow Protect paired stream. A validated Profile can use a dedicated reader. The paired `cam.stream_url`, Protect relay, output channels, preview and recording path are not reassigned.
- Profile choice and per-camera analysis FPS/maximum width are stored in a private local JSON file. Startup blocks a saved non-default choice until its pairing, source tokens, playability and view compatibility have been revalidated.
- Candidate readers are sampled before switching. Concurrent changes supersede stale candidates; failed candidates are stopped and the active input is retained. The analyzer does not silently move back to a higher-load stream.
- The Dashboard exposes declaration, measurements, discovery and playback states, reader state, settings and management login. Read-only APIs remain compatible. Mutating endpoints require a configured password, HTTPS, same-origin checks, a session cookie and a CSRF token. The Dashboard IP allowlist is not treated as authentication.
- The current camera-management work adds a Settings page, global defaults, camera-level snapshot/package/LPR/name overrides, versioned settings persistence, and separate models/runtime and reader diagnostics. This working tree still requires complete Python and Dashboard qualification for its exact SHA.
- Native LPR runs through a shared `PlateObservation` adapter contract. OSD OCR is not available and is rejected by the write API; the current OCR alphabet is unsuitable for Chinese plate prefixes.
- A nested `analysisStream` schema v1 is present in `GET /api/status`; its field definitions are in [hardwarestatus-api-contract.md](hardwarestatus-api-contract.md).
- GitHub Actions definitions cover Python/Ruff, Dashboard checks, synthetic-browser smoke, AIO image verification, exact-commit baseline comparison and gated GHCR publication. Qualification records are valid only for their exact source SHA. The GHCR workflow refuses an existing immutable commit tag and moves `:preview` only after digest validation.
- A manual, digest-pinned Preview Compose and operating instructions are in [deploy/preview/README.md](../deploy/preview/README.md).

## Implemented with qualification limits

- Independent-profile media tools are accepted only after the FFmpeg, FFprobe and runtime library hashes match the AIO build manifest. The AIO FFmpeg patch rejects RTSP redirects before following `Location` and rejects cross-origin SDP control targets. The independent-profile path also requires a numeric IP locator, uses TCP transport for probes, and strips dynamic-loader override variables from its child environment. These checks protect the independent profile path; they do not create an operating-system egress sandbox for unrelated application traffic.
- The media locator contains the credential inherited from Protect's paired RTSP URI when passed to FFprobe/FFmpeg. It is not returned in API data or logs, but same-UID or privileged processes can inspect the argument vector. The Preview host must not run untrusted local workloads.
- A candidate view is accepted only if its source token matches, its source-configuration token or explicit source bounds/rotation/mirror match, and its displayed aspect ratio maps to the paired profile. When the shared Protect reader has no FFprobe input observation, the paired ONVIF declaration supplies the comparison geometry; the candidate still needs its own decoded-frame observation. This does not prove optical calibration or event-coordinate equivalence on a real camera.
- Switching resets tracker geometry while retaining event history. Protect camera identity is retained. The existing event clock is used, but timestamp alignment between independent RTSP sessions has not been field-qualified.
- Person, vehicle, animal, package, license-plate and loitering behavior continues through the existing analyzer/tracker path. No physical camera event, region, snapshot or AI Key result has been qualified with a selected secondary Profile.
- The UI browser test uses a synthetic in-memory fixture. Its output and screenshot are not evidence of a discovered or playable camera Profile.

## Not yet qualified or completed

- A passing Actions result for one SHA does not qualify a later branch head. Check the Python suite, Ruff, frontend checks, browser run, AIO image build and baseline comparison for the exact source SHA before publication.
- The accepted 5b3d7ee Preview image is not rebuilt or replaced by this working-tree development. A later image needs complete Actions qualification and post-pull runtime verification for its exact new SHA.
- The current Preview container is an existing field-test environment. This branch work does not operate it, change its configuration, or claim its field results as evidence for the new code.
- The prior report of two same-source Profiles and a paired URI match is user-provided evidence. It has not been independently re-run or stored in this repository; the secondary stream remains unqualified unless a new bounded probe reports successful negotiation, packets, keyframe and decode.
- Hardware decode/VA-API/OpenVINO, sustained performance, all event types, crop/FOV mapping, timestamp synchronization, reconnect behavior under a real camera, and isolated Protect recording behavior require qualification on the future Intel AI host and an isolated Protect target.

## Safety boundary

The independent branch is developed on the personal Fork. The work described here does not alter the STABLE container, production Keystone data, Protect, NVR, cameras, reverse proxy or production networks. It does not publish an image, operate the Preview container, or submit an upstream pull request.
