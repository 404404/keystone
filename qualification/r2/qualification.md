# R2 offline qualification

## Scope

This worktree is `codex/r2-upstream-integration`. Its pre-merge HEAD is
`816adbdff59bbbaed227169456b71320bb5f91a1` and the upstream merge parent is
`fdbed5ea91f162c85bdd6f47610430c26a770a9a`. R1 `c50a13c` remains frozen.
No live Preview or production container was changed. No remote push,
deployment, release or upstream contribution was made.

## Evidence

| Check | Result |
| --- | --- |
| Ruff and Python compilation | PASS, 200 Python files compiled |
| Dashboard typecheck, tests and production build | PASS, 91 tests; built bundle matches the checked-in bundle |
| Locked oxlint | PASS under x86-64 emulation, 3 warnings, 0 errors. Native execution on the C3538 encountered an illegal instruction. |
| Real H.264 and HEVC sampling | PASS, 40 tests. Numbered, timestamped pictures cover the requested rate pairs, irregular input, relative and absolute PTS. Real H.264 FLV replay is checked against decoded source identities. |
| Reader, Consumer, clocks, rollback and relay isolation | Covered by the full Python suite and targeted regressions. See the full-suite result below. |
| VA-API software fault injection | PASS in the Python tests. Physical VA-API hardware was not available and remains PENDING. |
| Upstream and R1 comparison | Static test-function inventory in `test-coverage-inventory.md`. The original selected upstream tests passed 29 cases and selected R1 tests passed 4 cases. These are targeted comparisons. |
| Live Protect recording and event delivery | UNKNOWN. No live camera or recording verification was performed. |

The isolated test image is local image ID
`sha256:22d1a94f903765b741d18c061fb7eed037d030b59e11e3531443940bc8913b38`,
linux/amd64, Python 3.12.16 and FFmpeg/FFprobe 7.1.5. The test container uses
no network, a read-only source mount and reduced CPU shares. This is not a
new R2 image or an RS820+ hardware-acceleration qualification.

## Reproduction

From the R2 worktree, run `bash qualification/r2/run-tests.sh -q --tb=line`.
The script expects the existing `.keystone-b2r-testdeps` directory in the
workspace and the local `ghcr.io/seearms/keystone-aio:0.1.10` test image.
Set `KEYSTONE_TEST_DEPS` to use another prepared dependency directory.
The media tests require FFmpeg and FFprobe with libx264 and libx265.

The complete run before the final fixture correction had 5400 passed,
9 skipped and 1 failed in 1580.43 seconds. The failure was the
`courier-leaves` parking fixture. The corrected original three scenarios and
the independent package follow-up test subsequently passed together,
4 passed. The final complete-suite run passed **5401 tests, 9 skipped**
in **1727.71 seconds**, exit code 0. No skip was added to bypass a failing gate.
The original failure is classified in `failure-classification.md`.

## Deployment recommendation

R2 is an offline integration candidate. Do not deploy on the strength of
these tests alone. Validate actual VA-API on a suitable Intel host and
independently verify Protect recording and event delivery before a field
qualification. Keep the R1 release and its macOS gate unchanged.
