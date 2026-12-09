#!/usr/bin/env python3
"""Require a complete, explicit baseline/candidate comparison status record."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

_REQUIRED = (
    "baseline-ruff",
    "candidate-ruff",
    "baseline-full",
    "candidate-full",
    "baseline-timer-rerun",
    "candidate-timer-rerun",
)


def read_statuses(path: Path) -> dict[str, int]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise ValueError("qualification status file is missing or unreadable") from exc
    statuses: dict[str, int] = {}
    for line_number, line in enumerate(lines, 1):
        columns = line.split("\t")
        if len(columns) != 2:
            raise ValueError(f"invalid qualification status row {line_number}")
        label, raw_status = columns
        if label not in _REQUIRED:
            raise ValueError(f"unexpected qualification status label {label!r}")
        if label in statuses:
            raise ValueError(f"duplicate qualification status label {label!r}")
        if not raw_status.isdecimal():
            raise ValueError(f"invalid qualification status code for {label!r}")
        statuses[label] = int(raw_status)

    missing = [label for label in _REQUIRED if label not in statuses]
    if missing:
        raise ValueError("missing qualification results: " + ", ".join(missing))
    for label in ("candidate-ruff", "candidate-full"):
        if statuses[label] != 0:
            raise ValueError(f"required candidate check failed: {label}={statuses[label]}")
    return statuses


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("status_file", type=Path)
    parser.add_argument("--summary", type=Path)
    args = parser.parse_args()
    try:
        statuses = read_statuses(args.status_file)
    except ValueError as exc:
        print(f"::error::{exc}", file=sys.stderr)
        return 1

    lines = [
        "Baseline and candidate outcomes (focused reruns are reported independently):",
        *(f"- `{label}`: exit {statuses[label]}" for label in _REQUIRED),
        "Candidate Ruff and full-suite results are the required candidate checks.",
    ]
    print("\n".join(lines))
    if args.summary:
        with args.summary.open("a", encoding="utf-8") as summary:
            summary.write("\n".join(lines) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
