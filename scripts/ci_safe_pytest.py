"""Run pytest without forwarding raw output to a public CI log."""

from __future__ import annotations

import collections
import contextlib
import json
import os
import re
import sys
from pathlib import Path

import pytest

# Match python -m pytest: make the checkout root importable.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def safe_nodeid(nodeid: str) -> str:
    """Omit parameter values, paths outside tests, and unexpected identifiers."""
    name = nodeid.split("[", 1)[0]
    if re.fullmatch(r"tests/(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_-]+\.py(?:::[A-Za-z_][A-Za-z0-9_]*)+", name):
        return name
    return "OTHER_TEST"


def skip_category(longrepr: object) -> str:
    """Classify skip reasons without emitting their potentially sensitive text."""
    if not isinstance(longrepr, tuple) or len(longrepr) != 3 or not isinstance(longrepr[2], str):
        return "unknown"
    reason = longrepr[2].lower()
    for category, terms in (
        ("platform", ("platform", "macos", "windows", "linux only", "darwin")),
        ("executable", ("ffmpeg", "ffprobe", "tesseract", "executable")),
        ("model_or_asset", ("model", "weights", "fixture", "checkpoint")),
        ("dependency", ("module", "import", "not installed", "dependency")),
        ("environment", ("environment", "permission", "not available", "docker", "gpu")),
    ):
        if any(term in reason for term in terms):
            return category
    return "other"


class Results:
    def __init__(self) -> None:
        self.items: dict[str, dict[str, str]] = {}
        self.deselected: set[str] = set()
        self.collection_errors = 0
        self.skips: collections.Counter[tuple[str, str, str]] = collections.Counter()

    def pytest_itemcollected(self, item: pytest.Item) -> None:
        self.items[item.nodeid] = {}

    def pytest_deselected(self, items: list[pytest.Item]) -> None:
        self.deselected.update(item.nodeid for item in items)

    def pytest_collectreport(self, report: pytest.CollectReport) -> None:
        self.collection_errors += int(report.failed)

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        outcome = report.outcome
        if hasattr(report, "wasxfail"):
            outcome = "xfailed" if report.skipped else "xpassed"
        self.items.setdefault(report.nodeid, {})[report.when] = outcome
        if outcome == "skipped":
            self.skips[(safe_nodeid(report.nodeid), report.when, skip_category(getattr(report, "longrepr", None)))] += 1

    def summary(self) -> dict:
        counts: collections.Counter[str] = collections.Counter()
        failures: collections.Counter[tuple[str, str]] = collections.Counter()
        phases: collections.Counter[str] = collections.Counter()
        for nodeid, reports in self.items.items():
            if nodeid in self.deselected:
                continue
            for phase, outcome in reports.items():
                phases[f"{phase}:{outcome}"] += 1
            if reports.get("setup") == "failed" or reports.get("teardown") == "failed":
                result = "error"
            else:
                result = reports.get("call", reports.get("setup", "not_executed"))
                if result == "passed" and "call" not in reports:
                    result = "not_executed"
            counts[result] += 1
            for phase, outcome in reports.items():
                if outcome == "failed":
                    failures[(safe_nodeid(nodeid), phase)] += 1
        return {
            "collected_before_deselection": len(self.items),
            "deselected": len(self.deselected),
            "collection_errors": self.collection_errors,
            "outcomes": dict(sorted(counts.items())),
            "phases": dict(sorted(phases.items())),
            "failures": [
                {"test": name, "phase": phase, "count": count}
                for (name, phase), count in sorted(failures.items())
            ],
            "skips": [
                {"test": name, "phase": phase, "category": category, "count": count}
                for (name, phase, category), count in sorted(self.skips.items())
            ],
        }


@contextlib.contextmanager
def suppress_raw_output():
    sys.stdout.flush()
    sys.stderr.flush()
    saved = [os.dup(1), os.dup(2)]
    try:
        with open(os.devnull, "w") as sink:
            os.dup2(sink.fileno(), 1)
            os.dup2(sink.fileno(), 2)
            try:
                yield
            finally:
                sys.stdout.flush()
                sys.stderr.flush()
    finally:
        for fd, original in zip((1, 2), saved, strict=True):
            os.dup2(original, fd)
            os.close(original)


def main() -> int:
    results = Results()
    with suppress_raw_output():
        try:
            status = int(pytest.main(["-q", "--tb=no", "--show-capture=no", *sys.argv[1:]], plugins=[results]))
        except BaseException:
            status = 2
    print(json.dumps({"pytest_exit": status, **results.summary()}, indent=2, sort_keys=True))
    return status


if __name__ == "__main__":
    raise SystemExit(main())
