#!/usr/bin/env bash
# Qualify an immutable image without connecting it to external services.
set -euo pipefail
image=${1:?image digest required}
variant=${2:?cpu or intel required}
[[ "$variant" == cpu || "$variant" == intel ]]
name="keystone-r21-health-${GITHUB_RUN_ID:-local}-$$"
trap 'docker rm -f -v "$name" >/dev/null 2>&1 || true' EXIT

docker run --rm -i --network none --entrypoint python "$image" - "$variant" < scripts/qualify_r21_runtime.py
docker run --rm -i --network none --entrypoint python "$image" - <<'PY'
from keystone.aio_qualification import verify_aio_image
print(verify_aio_image())
PY

docker run -d --network none --name "$name" --memory 2g --tmpfs /data "$image" >/dev/null
for attempt in $(seq 1 90); do
  if docker exec "$name" python -c 'import urllib.request; urllib.request.urlopen("http://127.0.0.1:8088/healthz", timeout=2).read()' >/dev/null 2>&1; then
    echo "AIO_HEALTH_OK variant=$variant"
    exit 0
  fi
  if [[ $(docker inspect --format '{{.State.Running}}' "$name") != true ]]; then
    break
  fi
  sleep 2
done
echo "AIO_HEALTH_FAILED variant=$variant" >&2
exit 1
