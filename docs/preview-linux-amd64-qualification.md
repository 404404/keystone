# Linux AMD64 Preview Qualification

Status: **not qualified** for the current development branch.

At the recorded check, the remote branch `codex/independent-analysis-camera-management`
pointed to `acf9ebe626d55d7dc699aa2c470f90434bb97afb`. No Actions run was returned for that
SHA or its preceding feature commits, even though the repository reports Actions enabled and
the branch-specific workflow files are active and include this branch. The cause is unresolved.
The successful runs for `5b3d7ee85614f75bd5829a60f23bf4a9f5f7c87b` qualify only that older SHA.
Do not treat missing runs as success or publish an image until the exact candidate SHA has a
complete AMD64 and baseline result set.

This qualification is for the standalone Linux AMD64 AIO Preview. It is not an upstream
release qualification, a multi-platform release qualification, or production approval.

## Required checks

The `Linux AMD64 Preview Qualification` workflow calls the repository CI with the exact
source SHA and requires all of these checks:

- Ubuntu 24.04 x86_64 Compose setup.
- Python 3.12 and 3.13 Ruff plus complete pytest suites.
- Dashboard lint, typecheck, tests, production build, and browser tests.
- Linux AMD64 AIO CPU image build from `docker/Dockerfile.aio`.
- Runtime verification of the built image's revision, architecture, entrypoint, example
  configuration, Python modules, embedded Dashboard, and FFmpeg/FFprobe provenance.
- Protocol-level RTSP redirect, loop, SDP control-target, and normal decode tests executed
  inside that actual AIO image with Docker networking disabled.
- Baseline comparison against upstream main, with complete baseline/candidate Ruff and test
  results plus separate focused timer rerun results.

The feature branch is present in `ci-push.yml` and calls the shared CI with
`linux_amd64_preview: true`. That mode runs Linux AMD64 qualification checks while explicitly
skipping `macos-test` and the Linux ARM matrix entry. Those results must remain **skipped / not
run**, never pass. Cross-platform compatibility remains unqualified. Existing branches keep
their prior full matrix behavior.

## Publisher rules

The Publisher accepts only a `preview-<40-character-source-SHA>` tag on the clean development
branch after successful Linux AMD64 Preview and baseline runs for that exact SHA. It refuses an
existing `sha-<SHA>` package tag, builds only `linux/amd64`, and records the registry index
digest, platform manifest digest, and local image ID as distinct identifiers.

Before moving the floating `preview` tag, it pulls the published image by its platform manifest
digest and runs the image, configuration, Dashboard, FFmpeg provenance, and RTSP protocol tests
against that pulled image. No image is published when a required check fails. Publishing does
not deploy or start a container.

## Current qualification record

This file describes the gate contract. Run IDs, cross-platform outcomes, exact source SHA, and
image digests belong to the successful GitHub Actions artifacts and are not inferred from local
tests or from another commit. No Dashboard screenshot, browser result, candidate image digest,
or current-branch qualification result is available yet.
