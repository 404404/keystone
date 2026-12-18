#!/usr/bin/env bash
# Exercise the actual packaged Analyzer across two starts of the same isolated AIO container.
set -euo pipefail

image=${1:?pass the qualified AIO image}
state=$(mktemp -d "${RUNNER_TEMP:-/tmp}/keystone-profile-restart-XXXXXX")
name="$(basename "$state")"
trap 'docker rm -f "$name" >/dev/null 2>&1 || true' EXIT

docker create --name "$name" --network none --security-opt no-new-privileges \
  --cpuset-cpus 0-1 --memory 2g \
  --mount "type=bind,src=$state,dst=/qualification-state" \
  --entrypoint python "$image" /app/scripts/rtsp_safety_smoke.py \
  --restart-check-dir /qualification-state >/dev/null

for phase in SAVED RESTORED; do
  if ! docker start -a "$name" >"$state/$phase.log" 2>&1; then
    echo "Profile restart qualification failed during $phase (container exit: $(docker inspect --format '{{.State.ExitCode}}' "$name"))" >&2
    # The fixture is isolated, but never publish arbitrary exception text or URLs.
    python3 - "$state/$phase.log" <<'PY' >&2
import re
import sys
from pathlib import Path

lines = Path(sys.argv[1]).read_text(encoding="utf-8", errors="replace").splitlines()
for line in lines[-80:]:
    frame = re.fullmatch(r'\s*File "([^"]+)", line (\d+), in ([A-Za-z_<>][\w<>]*)', line)
    if frame:
        print(f"trace_frame={Path(frame[1]).name}:{frame[2]}:{frame[3]}")
        continue
    error = re.match(r"^([A-Za-z_][\w.]*(?:Error|Exception|Exit))(?::|$)", line)
    if error:
        print(f"exception_type={error[1]}")
        for reason in (
            "isolated pairing startup failed",
            "isolated discovery failed before persistence",
            "persisted profile did not resume real analysis",
            "restored profile is not the active RTSP input",
        ):
            if reason in line:
                print(f"failure_reason={reason}")
                break
PY
    exit 1
  fi
  if [[ $(docker inspect --format '{{.State.ExitCode}}' "$name") != 0 ]] ||
     ! grep -Fxq "RTSP_PROFILE_RESTART_${phase}_OK" "$state/$phase.log"; then
    echo "Profile restart qualification missing $phase success marker" >&2
    exit 1
  fi
done
echo 'RTSP_PROFILE_CONTAINER_RESTART_OK'
