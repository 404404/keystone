# Keystone Independent Analysis Preview

The Preview remains a manual deployment. The Compose service has its own data directory, PostgreSQL database, Keystone state and AI Port identity. It uses an immutable GHCR digest, has no automatic restart, and is behind the `manual-preview` Compose profile. The workflow never deploys or starts it.

The feature and qualification boundary is recorded in [the ONVIF Preview implementation status](../../docs/onvif-independent-analysis-preview.md).

The default Compose settings keep both the Keystone Protect device and AI Port disabled. `PREVIEW_CONTROLLER_HOST` defaults to the RFC 5737 documentation address `192.0.2.1`; replace it only when preparing a separately authorized test Protect system. The Preview must not reuse production data, device identity, controller credentials or production networks.

## Build and qualify

After the independent branch has been pushed with authorization, GitHub Actions runs the full Python and Dashboard checks, browser smoke tests, AIO image qualification and baseline comparison on the branch. The Dashboard browser artifact uses a clearly synthetic camera fixture; it is UI test evidence, not a real camera discovery result.

The GHCR Publisher is triggered only by a `preview-<full-commit-sha>` tag. It verifies the exact source commit is on `codex/onvif-independent-analysis`, requires successful branch CI and baseline qualification for that commit, then reruns both workflows. It builds `docker/Dockerfile.aio` for `linux/amd64`, pushes `ghcr.io/404404/keystone:sha-<commit>`, pulls the resulting digest and validates the image and embedded Dashboard. Only after those checks does it move `ghcr.io/404404/keystone:preview` to that digest. It never pushes `latest` or an upstream release tag and never deploys.

The Publisher artifact is named `keystone-preview-release-<commit>` and contains `qualification.json` and `SHA256SUMS`. Verify it with `sha256sum -c SHA256SUMS`. The manifest records the immutable image tag, digest, branch CI run ID, baseline qualification run ID and Publisher run ID. The branch CI artifacts include full test logs and environments, the generated Dashboard bundle, a synthetic browser screenshot and the local AIO image qualification record.

To request a future publication, the repository owner must first authorize pushing the exact reviewed feature branch and then authorize the release tag. The manual tag command is:

~~~sh
git tag "preview-$(git rev-parse HEAD)" "$(git rev-parse HEAD)"
git push origin "refs/tags/preview-$(git rev-parse HEAD)"
~~~

Do not run that command before the owner has authorized the public push and GHCR publication.

## Prepare a manual DSM deployment

1. Create a new empty Preview directory and copy `compose.yaml`, `.env.example` and this README into it. Set `.env` permissions to `0600`.
2. Set `PREVIEW_IMAGE` to the exact qualified immutable reference, for example `ghcr.io/404404/keystone@sha256:<digest-from-qualification.json>`. Do not use the floating `preview` tag for deployment.
3. Set a dedicated Preview data path, the existing `macvlan_net` name with a separately reserved Preview IP, a new management bridge name, and the exact Dashboard caller IP/CIDR. The read-only check on this host found no Docker network using `172.29.109.0/29`; verify that subnet against the host routes before creating the bridge. Verify the macvlan IP against DHCP reservations and LAN neighbors before assigning it. Do not point these entries at production data or production management networks.
4. Set a unique management password of at least 16 characters. Management writes require HTTPS. If a reverse proxy terminates HTTPS, set `PREVIEW_MANAGEMENT_TRUSTED_PROXIES` to that exact proxy address and configure it to send `X-Forwarded-Proto: https`. The Dashboard caller allowlist is not authentication.
5. Keep `PREVIEW_DEVICE_ENABLED=false` and `PREVIEW_AIPORT_ENABLED=false` for offline inspection. The read-only Dashboard is bound to loopback by default. Do not alter the host's existing networks or reverse proxy as part of this procedure.
6. Keep `PREVIEW_CPUSET=0-1` and `PREVIEW_MEMORY_LIMIT=1g` for the initial Preview. The service is pinned to the first two CPU cores with a 1 GiB memory cap and low CPU scheduling weight. Check that the DSM host exposes CPU IDs 0 and 1 before starting; change the mask only after reviewing host capacity.
7. Validate without starting the service:

   ~~~sh
   docker compose --profile manual-preview config
   docker compose --profile manual-preview pull
   image_ref="$(sed -n 's/^PREVIEW_IMAGE=//p' .env)"
   docker image inspect "$image_ref"
   ~~~

   Review the rendered Compose, digest and network names before deployment. This project has no `up` command in its automated workflow.

## ONVIF field verification

Only after authorization, run the discovery tool against a separately approved test camera and Protect target. With the service disabled, the one-shot command does not start Keystone or PostgreSQL, but it joins the configured networks and directly contacts the camera:

~~~sh
docker compose --profile manual-preview run --rm --no-deps -it \
  --entrypoint python keystone-analysis-preview \
  /app/scripts/onvif_profile_verify.py --label normal-1440p
~~~

Run one test for a regular 2560×1440 camera and another for the ultra-wide model. Each TCP or UDP probe is bounded to 20 seconds; the report separately records negotiation, media packets, keyframe observation and decoded frames. The tool prompts without echoing the RTSP locator or password. Do not copy its output into public issues, tracked files or artifacts: device tokens and SourceTokens are installation-specific, even though the tool omits URLs and authentication data from its report.

The helper must pass a credential-bearing RTSP locator in the FFprobe child process argument vector. Same-UID or privileged processes may inspect that argument. Run it only in an isolated Preview environment without untrusted local users or processes. The probe watches FFmpeg diagnostics and terminates when a redirect is reported, but process-level monitoring is not an operating-system network egress sandbox and cannot guarantee that a redirected connection was never attempted. Keep the Preview camera network dedicated and restricted; redirect handling remains a Preview security qualification item.

## Single-camera acceptance and rollback

After the owner authorizes a separate Preview deployment and supplies an isolated Protect target, set `PREVIEW_DEVICE_ENABLED=true` and `PREVIEW_AIPORT_ENABLED=true` only if the test requires those services. Start it manually with:

~~~sh
docker compose --profile manual-preview up -d keystone-analysis-preview
~~~

Keep one camera paired, default to `Follow Protect paired stream`, refresh profiles, and record which Profiles are merely discovered, source-matched, playable, incompatible or not observed. Select only a playable Profile with a verified matching view. Confirm that Protect's original stream path and recordings remain unchanged, then check analyzer reader state, actual dimensions/FPS, events, regions, screenshots and timestamps. Do not treat a synthetic Dashboard fixture or a profile declaration as a successful field test.

To stop and remove only the Preview container, run `docker compose --profile manual-preview down`. Preserve its independent `data` directory until the owner decides whether to keep or remove the Preview state. Do not use `down -v` or point cleanup commands at a production directory. No production Keystone, Protect configuration, NVR, camera, Lucky proxy or network is part of this rollback.
