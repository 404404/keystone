#!/usr/bin/env bash
set -euo pipefail

max_attempts=3
retry_delay_seconds="${PLAYWRIGHT_INSTALL_RETRY_DELAY_SECONDS:-15}"
if [[ ! "$retry_delay_seconds" =~ ^[0-9]+$ ]]; then
  echo "PLAYWRIGHT_INSTALL_RETRY_DELAY_SECONDS must be a non-negative integer" >&2
  exit 2
fi

for ((attempt = 1; attempt <= max_attempts; attempt++)); do
  if npx playwright install --with-deps chromium; then
    printf 'PLAYWRIGHT_CHROMIUM_INSTALL_OK attempt=%d\n' "$attempt"
    exit 0
  else
    install_status=$?
  fi

  if ((attempt == max_attempts)); then
    break
  fi
  printf 'Playwright Chromium installation failed on attempt %d/%d with exit %d; retrying.\n' \
    "$attempt" "$max_attempts" "$install_status" >&2
  sleep "$retry_delay_seconds"
done

printf 'Playwright Chromium installation failed after %d attempts with exit %d.\n' \
  "$max_attempts" "$install_status" >&2
exit "$install_status"
