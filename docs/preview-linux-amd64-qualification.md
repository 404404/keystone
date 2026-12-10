# Linux AMD64 Preview Qualification

Status: qualification pending for the clean development branch's next commit.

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

This branch is excluded from the regular cross-platform push matrix while this work is scoped
to the RS820+ Linux AMD64 Preview. The `macos-test` job is explicitly skipped for that gate,
and Linux ARM is not run. Neither result is reported as passing or substituted for the AMD64
qualification. Cross-platform compatibility remains unqualified.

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
tests or from another commit.
