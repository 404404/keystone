#!/usr/bin/env bash
# Run only on an isolated CI runner: the fixture binds an ephemeral host loopback port.
set -euo pipefail

image=${1:?pass the qualified AIO image}
state=$(mktemp -d "${RUNNER_TEMP:-/tmp}/keystone-profile-browser-XXXXXX")
name="$(basename "$state")"
trap 'docker rm -f "$name" >/dev/null 2>&1 || true' EXIT

docker run -d --name "$name" --network host --security-opt no-new-privileges \
  --mount "type=bind,src=$state,dst=/qualification-state" \
  --entrypoint python "$image" /app/scripts/profile_browser_fixture.py /qualification-state >/dev/null
for attempt in $(seq 1 120); do
  if test -s "$state/browser-port"; then break; fi
  test "$(docker inspect --format '{{.State.Running}}' "$name")" = true
  sleep 1
done
test -s "$state/browser-port"
KEYSTONE_BROWSER_FIXTURE_URL="https://127.0.0.1:$(cat "$state/browser-port")" \
  node web/profile-browser-e2e.mjs
