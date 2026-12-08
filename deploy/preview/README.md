# Keystone Phase 1 Preview

This Compose project is a manual, isolated Preview template. It uses its own /data bind mount for the AIO database, Keystone state, and AI Port identity. It never mounts the production data directory. The service has a manual-preview profile and restart policy no; the workflow only builds and exports an image archive and never deploys or starts this service.

## Obtain the Preview image

After the repository branch containing the workflows has been pushed to the fork, manually run **Phase 1 Preview Image** in GitHub Actions and keep source_sha set to the frozen Phase 1 commit cf54613ff943c096d8d999a02c277f5fc8da673b. The workflow runs the repository CI, builds docker/Dockerfile.aio for linux/amd64, performs static image checks, and uploads a Docker image archive as a workflow artifact. It does not log in to or push to GHCR. If CI fails, the artifact is marked UNQUALIFIED; it is not reported as a passing Preview.

Download and extract the artifact into a new, empty Preview directory. The artifact contains keystone-preview-<sha>.tar, compose.yaml, .env.example, onvif_profile_verify.py, a SHA-256 checksum, and the qualification status. Check the archive with sha256sum -c SHA256SUMS, then load it with docker load -i keystone-preview-<sha>.tar.

## Prepare a manual DSM deployment

1. Copy .env.example to .env. Keep this file private.
2. Set PREVIEW_SOURCE_SHA to the image SHA and check that PREVIEW_IMAGE matches the loaded tag.
3. Set the existing camera-facing macvlan network name, the existing management bridge network name, a free Preview AI Port IP, the Protect controller host, and a narrow Dashboard caller address/CIDR. Confirm the Preview IP is free and belongs to the macvlan subnet before starting anything.
4. Run docker compose --profile manual-preview config and review the rendered Compose. The required variables intentionally have no defaults, so the project refuses to render when a controller, network, IP, or Dashboard allowlist is missing.
5. The configured dashboard host port is bound to loopback. A caller attached to the management network can reach the Dashboard at http://keystone-profile-preview:8088; the local DSM host can use http://127.0.0.1:<PREVIEW_DASHBOARD_HOST_PORT>. The Dashboard has no login, so keep the management network restricted and set PREVIEW_WEB_ALLOWED_CLIENTS to the exact caller or a narrow CIDR.
6. Do not run the service until a separate Preview deployment is explicitly authorized. Do not pair a production camera to it as part of the read-only discovery check.

When a separate test Protect target and a test camera are authorized, the tool can run as a one-shot command without starting the Preview service:

~~~sh
docker compose --profile manual-preview run --rm --no-deps -it \
  --entrypoint python keystone-profile-preview \
  /opt/onvif_profile_verify.py --label normal-1440p
~~~

Run it once for a normal 2560×1440 camera and once for the ultra-wide camera. The tool prompts without echoing the RTSP locator and password, makes only ONVIF reads and RTSP probes, and prints profile declarations, SourceTokens, safe discovery status codes, and measured video parameters. The current FFprobe helper includes the RTSP locator in its child-process arguments; use an isolated test container with no untrusted process users and do not save raw process diagnostics.

The one-shot command joins the configured networks but does not start the Keystone service or its database. It still contacts the camera and therefore requires explicit authorization and credentials from the owner.
