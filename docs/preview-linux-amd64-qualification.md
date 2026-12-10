# Linux AMD64 Preview Qualification

Status: **not qualified** for the current development branch.

The frozen formal candidate `0a22d7c4f471b09501916a51ed0b2bea21a1d3b6` has no AMD64 or baseline
qualification runs. A separate minimal push diagnostic completed successfully, proving that a
push can trigger a registered workflow in this repository. The cause of the older workflow
non-trigger remains unresolved. Do not treat missing runs as success or publish an image until a
new exact candidate SHA has complete V2 AMD64 and baseline result sets.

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

The development branch uses three V2 push entries: `preview-linux-amd64-push-v2.yml`,
`baseline-push-v2.yml`, and `ci-push-v2.yml`. They match only
`codex/independent-analysis-camera-management` and call the existing reusable qualification
workflows with the exact pushed SHA. The old entries remain for their prior branches and no
longer duplicate runs for this development branch. The CI V2 entry uses
`linux_amd64_preview: true`; its Linux AMD64 results do not qualify macOS or Linux ARM. Those
platforms remain **not run / unqualified**, never pass. Cross-platform compatibility remains
unqualified.

## Publisher rules

The Publisher accepts only a `preview-<40-character-source-SHA>` tag on the development branch
after successful runs from the exact V2 workflow paths, event, branch, repository, workflow IDs,
and SHA. It requires the V2 gate jobs and verifies the baseline artifact records both exact
revisions and the complete comparison status/log set. It then reruns Linux AMD64 and baseline
qualification for the tag's exact SHA. It refuses an existing `sha-<SHA>` package tag, builds
only `linux/amd64`, and records the registry index digest, platform manifest digest, and local
image ID as distinct identifiers.

Before moving the floating `preview` tag, it pulls the published image by its platform manifest
digest and runs the image, configuration, Dashboard, FFmpeg provenance, and RTSP protocol tests
against that pulled image. No image is published when a required check fails. Publishing does
not deploy or start a container.

## Current qualification record

This file describes the gate contract. Run IDs, cross-platform outcomes, exact source SHA, and
image digests belong to the successful GitHub Actions artifacts and are not inferred from local
tests or from another commit. The minimal trigger diagnostic is not qualification evidence. No
Dashboard screenshot, browser result, candidate image digest, or V2 candidate qualification
result is available until the exact new candidate completes its required workflows.
