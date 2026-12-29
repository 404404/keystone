"""Validate the personal PR event and exact checked-out source revision."""

import json
import os
import re
import subprocess
from pathlib import Path

REPOSITORY = "404404/keystone"
PREFIXES = ("feature/", "integration/", "fix/")


def valid_source(event, repository, event_name, requested_sha, checkout_sha):
    """Accept only an internal PR to develop at its exact head revision."""
    try:
        pr = event["pull_request"]
        head, base = pr["head"], pr["base"]
        branch = head["ref"]
        return (
            event_name == "pull_request"
            and repository == REPOSITORY
            and head["repo"]["full_name"] == REPOSITORY
            and base["repo"]["full_name"] == REPOSITORY
            and base["ref"] == "develop"
            and isinstance(branch, str)
            and any(branch.startswith(prefix) and len(branch) > len(prefix) for prefix in PREFIXES)
            and isinstance(requested_sha, str)
            and re.fullmatch(r"[0-9a-f]{40}", requested_sha) is not None
            and head["sha"] == requested_sha == checkout_sha
        )
    except (KeyError, TypeError):
        return False


def main():
    try:
        event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=True
        )
        valid = valid_source(
            event,
            os.environ.get("GITHUB_REPOSITORY"),
            os.environ.get("GITHUB_EVENT_NAME"),
            os.environ.get("SOURCE_SHA"),
            result.stdout.strip(),
        )
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        valid = False
    print("PERSONAL_SOURCE_VERIFIED" if valid else "PERSONAL_SOURCE_REJECTED")
    return 0 if valid else 1


if __name__ == "__main__":
    raise SystemExit(main())
