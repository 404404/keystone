#!/usr/bin/env python3
"""Verify a formal fork release against the exact successful main CI run."""
import argparse
import json
import os
import re
import subprocess

from release import read_version

REPOSITORY = "404404/keystone"
WORKFLOW = ".github/workflows/ci-push.yml"


def output(*args):
    return subprocess.check_output(args, text=True).strip()


def validate_run(run, sha):
    return (
        run.get("path") == WORKFLOW
        and run.get("event") == "push"
        and run.get("head_branch") == "main"
        and run.get("head_sha") == sha
        and run.get("status") == "completed"
        and run.get("conclusion") == "success"
        and (run.get("head_repository") or {}).get("full_name") == REPOSITORY
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--sha", required=True)
    parser.add_argument("--run")
    parser.add_argument("--tag")
    args = parser.parse_args()
    if os.environ.get("GITHUB_REPOSITORY") != REPOSITORY:
        parser.error("unexpected repository")
    if not re.fullmatch(r"[0-9a-f]{40}", args.sha):
        parser.error("full commit SHA required")
    version = read_version()
    if not re.fullmatch(r"\d+\.\d+\.\d+", version) or tuple(map(int, version.split("."))) < (0, 100, 0):
        parser.error("formal fork releases require version 0.100.0 or newer")
    if output("git", "rev-parse", "HEAD") != args.sha:
        parser.error("checkout does not match candidate")
    main_sha = output("git", "ls-remote", "origin", "refs/heads/main").split()[0]
    if main_sha != args.sha:
        parser.error("candidate is no longer main HEAD")
    if args.tag and (args.tag != f"v{version}" or output("git", "rev-parse", f"{args.tag}^{{commit}}") != args.sha):
        parser.error("tag does not match version and commit")
    if args.run:
        runs = [json.loads(output("gh", "api", f"repos/{REPOSITORY}/actions/runs/{args.run}"))]
    else:
        data = json.loads(output("gh", "api", f"repos/{REPOSITORY}/actions/workflows/ci-push.yml/runs?branch=main&event=push&per_page=100"))
        runs = data["workflow_runs"]
    if not any(validate_run(run, args.sha) for run in runs):
        parser.error("no successful exact-SHA full main CI")
    print(f"Verified fork release {version} at {args.sha}")


if __name__ == "__main__":
    main()
