#!/usr/bin/env bash
# Exercise only a new, isolated synthetic volume and container.
set -euo pipefail
image=${1:?local image required}
name="keystone-qualification-${GITHUB_RUN_ID:-local}-$$"
volume="${name}-data"
stage=initialization
cleanup() {
  docker rm -f -v "$name" >/dev/null 2>&1 || true
  docker volume rm "$volume" >/dev/null 2>&1 || true
}
trap cleanup EXIT
trap 'echo "AIO_FAILED stage=$stage" >&2' ERR

docker volume create "$volume" >/dev/null 2>&1
# The app owns /data, and PostgreSQL needs traversal through its parent.
docker run --rm --network none --user 0 --entrypoint sh \
  --mount "type=volume,src=$volume,dst=/data" "$image" -ec '
    chown keystone:postgres /data
    chmod 0750 /data
    install -d -m 0750 -o root -g keystone /data/config
  ' >/dev/null 2>&1

stage=startup
docker run -d --network none --name "$name" --memory 2g \
  --mount "type=volume,src=$volume,dst=/data" \
  -e KEYSTONE_CONTROLLER_HOST=127.0.0.1 \
  -e KEYSTONE_CONTROLLER_FINGERPRINT="$(printf '%064d' 0)" \
  -e KEYSTONE_DEVICE_ENABLED=false -e KEYSTONE_AIPORT_ENABLED=true \
  -e KEYSTONE_EMBEDDINGS_ENABLED=false -e KEYSTONE_VISION_PROVIDER=disabled \
  "$image" >/dev/null 2>&1

wait_ready() {
  local attempt
  for attempt in $(seq 1 90); do
    if docker exec "$name" python -c '
import urllib.request
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
for path in ("/healthz", "/"):
    with opener.open("http://127.0.0.1:8088" + path, timeout=2) as response:
        assert response.status == 200 and response.read()
' >/dev/null 2>&1; then
      return 0
    fi
    test "$(docker inspect --format '{{.State.Running}}' "$name" 2>/dev/null)" = true || return 1
    sleep 2
  done
  return 1
}
wait_ready
echo AIO_HEALTH_AND_DASHBOARD_OK

stage=database_write
docker exec --user postgres "$name" psql -h /run/postgresql -U postgres -d postgres \
  -v ON_ERROR_STOP=1 -q -c 'CREATE TABLE public.qualification_probe (value integer NOT NULL); INSERT INTO public.qualification_probe VALUES (42);' \
  >/dev/null 2>&1
docker exec --user keystone "$name" python -c '
import sqlite3
with sqlite3.connect("/data/state/qualification-probe.sqlite") as db:
    db.execute("CREATE TABLE qualification_probe (value INTEGER NOT NULL)")
    db.execute("INSERT INTO qualification_probe VALUES (42)")
' >/dev/null 2>&1
echo AIO_DATABASE_WRITE_OK

stop_cleanly() {
  docker stop --time 45 "$name" >/dev/null 2>&1
  test "$(docker inspect --format '{{.State.ExitCode}}' "$name" 2>/dev/null)" = 0
}
stage=first_shutdown
stop_cleanly
stage=restart
docker start "$name" >/dev/null 2>&1
wait_ready
stage=database_persistence
test "$(docker exec --user postgres "$name" psql -h /run/postgresql -U postgres -d postgres \
  -v ON_ERROR_STOP=1 -qtA -c 'SELECT value FROM public.qualification_probe' 2>/dev/null)" = 42
docker exec --user keystone "$name" python -c '
import sqlite3
with sqlite3.connect("file:/data/state/qualification-probe.sqlite?mode=ro", uri=True) as db:
    assert db.execute("SELECT value FROM qualification_probe").fetchone() == (42,)
' >/dev/null 2>&1
echo AIO_DATABASE_PERSISTENCE_OK
stage=second_shutdown
stop_cleanly
echo AIO_RESTART_AND_CLEAN_SHUTDOWN_OK
