#!/usr/bin/env bash
set -euo pipefail

root=$(cd "$(dirname "$0")/../.." && pwd)
workspace=$(cd "$root/../.." && pwd)
deps=${KEYSTONE_TEST_DEPS:-"$workspace/.keystone-b2r-testdeps"}
temp="$root/qualification/r2/test-tmp"
mkdir -p "$temp/keystone_perception-0.1.0.dist-info" \
  "$temp/keystone_r2_qualification-0.0.0.dist-info"
printf 'Metadata-Version: 2.3\nName: keystone-perception\nVersion: 0.1.0\n' \
  > "$temp/keystone_perception-0.1.0.dist-info/METADATA"
printf '[keystone_perception.local_models]\nkeystone_perception = keystone_perception.local_models:local_models\n' \
  > "$temp/keystone_perception-0.1.0.dist-info/entry_points.txt"
printf 'Metadata-Version: 2.3\nName: keystone-r2-qualification\nVersion: 0.0.0\n' \
  > "$temp/keystone_r2_qualification-0.0.0.dist-info/METADATA"
printf '[keystone_perception.local_models]\nkeystone = keystone.perception_models:local_models\n' \
  > "$temp/keystone_r2_qualification-0.0.0.dist-info/entry_points.txt"

exec docker run --rm --network none --read-only --cpu-shares 128 \
  -v "$root:/work:ro" -v "$deps:/deps:ro" -v "$temp:/test-tmp" \
  -v "$root/src/keystone:/usr/local/lib/python3.12/site-packages/keystone:ro" \
  -v "$root/packages/keystone-perception/src/keystone_perception:/usr/local/lib/python3.12/site-packages/keystone_perception:ro" \
  -v "$temp/keystone_perception-0.1.0.dist-info:/usr/local/lib/python3.12/site-packages/keystone_perception-0.1.0.dist-info:ro" \
  -v "$temp/keystone_r2_qualification-0.0.0.dist-info:/usr/local/lib/python3.12/site-packages/keystone_r2_qualification-0.0.0.dist-info:ro" \
  -w /work --entrypoint env ghcr.io/seearms/keystone-aio:0.1.10 -i \
  PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin HOME=/tmp \
  PYTHONPATH=/work/src:/work/packages/keystone-perception/src:/deps \
  PYTHONDONTWRITEBYTECODE=1 TMPDIR=/test-tmp OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 \
  timeout "${KEYSTONE_TEST_TIMEOUT:-1800}" \
  python -m pytest -p no:cacheprovider --basetemp="/test-tmp/pytest-$$" "$@"
