# Fork formal releases

Formal releases are prepared separately from Preview. The frozen runtime candidate is not
published by this document or by the release-preparation branch.

Use a numeric version in the fork's reserved series starting at 0.100.0. This passes the
existing version parser and Python package version rules and produces valid Docker tags
such as 0.100.0 and 0.100.0-intel. Choose the actual version and release notes during
release review. Run scripts/release.py VERSION --notes FILE in a dedicated release change.

The full Cross-platform CI push on this repository's main must succeed for the exact
current main SHA. Fork Release checks the workflow identity, push event, repository,
branch, SHA, version and release notes before creating the version tag and GitHub release.
Full CI includes the macOS Python, Ruff and FFmpeg checks, AIO image
qualification, and Homebrew Formula generation, installation and tests. The
formal AIO job requires successful macOS tests. A cancelled or queued macOS
job leaves qualification incomplete. GitHub's hosted runner capacity can
delay or cancel a job before a runner starts; inspect its check annotations.
The Linux AMD64 Preview workflow remains a separate, faster qualification
path and does not establish formal release eligibility.

Homebrew tests use a local tap and the fork's source archive. No upstream
Homebrew tap is updated. The full CI run includes the Homebrew result on
pull requests targeting main and on main pushes.
An existing tag must resolve to the same commit. The Docker workflow is dispatched on that
tag and independently verifies the exact main CI run and tag before publishing to
ghcr.io/404404. It publishes full version tags only. Preview tags and their qualification
workflows remain separate. The fork does not publish to the upstream Homebrew tap.

Required token permissions are contents:write and actions:write for Fork Release,
actions:read for the Docker gate, and packages:write for Docker publication. Repository
settings must allow these operations. The fork does not require an upstream tap token.
No dedicated signing or attestation verification is configured here. Review provenance,
SBOM and signing requirements before declaring formal publication qualified.

Do not manually push version tags or run the Docker publisher before the release gate.
If a publication partially fails, inspect existing registry tags and their revisions before
retrying. No automatic latest or upstream version tag is written.
