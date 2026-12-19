#!/bin/sh
# Build local AIO variants only. Publishing and deployment are separate operations.
set -eu
case "${1:-}" in
  cpu|intel) targets="$1" ;;
  both) targets="cpu intel" ;;
  *) echo "Usage: $0 cpu|intel|both" >&2; exit 2 ;;
esac
root=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
for target in $targets; do
  docker buildx build --load --platform linux/amd64 \
    --file "$root/docker/Dockerfile.aio" --target "$target" \
    --tag "keystone-r21-${target}:local" "$root"
done
