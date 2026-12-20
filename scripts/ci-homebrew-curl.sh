#!/usr/bin/env bash
# Homebrew still verifies each resource's declared SHA256 after download.
set -euo pipefail
args=()
original=("$@")
rewritten=0
for arg in "$@"; do
  if [[ "$arg" == https://ftp.gnu.org/gnu/* ]]; then
    args+=("${arg/https:\/\/ftp.gnu.org\/gnu\//https:\/\/mirrors.kernel.org\/gnu\/}")
    rewritten=1
  else
    args+=("$arg")
  fi
done
if (( rewritten == 1 )); then
  if /usr/bin/curl "${args[@]}"; then
    exit 0
  fi
fi
exec /usr/bin/curl "${original[@]}"
