"""Fail-closed command-line handling for diagnostic scripts."""

import argparse
import logging
import sys


class SafeArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, "Invalid diagnostic arguments\n")


def safe_tags(tags):
    allowed = {
        "person",
        "vehicle",
        "animal",
        "background",
        "multi",
        "occlusion",
        "occluded",
        "small",
        "low_light",
        "night",
        "people",
        "vehicles",
        "animals",
        "multi_target",
        "empty",
        "day",
        "crowd",
    }
    return list(dict.fromkeys(tag if tag in allowed else "other" for tag in tags))


def run_safely(main):
    previous_disable = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        main()
    except Exception:
        print("DIAGNOSTIC_FAILED", file=sys.stderr)
        raise SystemExit(1) from None
    finally:
        logging.disable(previous_disable)
