#!/usr/bin/env python3
"""Validate the exact V2 GitHub Actions run and its required job result."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any


def _read_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError("qualification API response is missing or invalid") from exc
    if not isinstance(value, dict):
        raise ValueError("qualification API response is not an object")
    return value


def select_qualification_run(
    runs_response: dict[str, Any],
    *,
    workflow_path: str,
    workflow_name: str,
    workflow_id: int,
    repository: str,
    branch: str,
    source_sha: str,
) -> int:
    """Return the latest completed push run for the exact V2 workflow and SHA."""
    if (
        not isinstance(workflow_path, str)
        or not workflow_path.startswith(".github/workflows/")
        or not workflow_name
        or not isinstance(workflow_id, int)
        or isinstance(workflow_id, bool)
        or workflow_id <= 0
        or not repository
        or not branch
        or not isinstance(source_sha, str)
        or len(source_sha) != 40
        or any(char not in "0123456789abcdef" for char in source_sha)
    ):
        raise ValueError("the required V2 workflow identity or candidate SHA is invalid")

    runs = runs_response.get("workflow_runs")
    if not isinstance(runs, list):
        raise ValueError("workflow run list is missing")

    matching = []
    for run in runs:
        if not isinstance(run, dict):
            continue
        head_repository = run.get("head_repository")
        if (
            run.get("path") == workflow_path
            and run.get("name") == workflow_name
            and run.get("workflow_id") == workflow_id
            and run.get("event") == "push"
            and run.get("head_branch") == branch
            and run.get("head_sha") == source_sha
            and isinstance(head_repository, dict)
            and head_repository.get("full_name") == repository
        ):
            matching.append(run)
    if not matching:
        raise ValueError("no run exists for the exact V2 workflow, repository, branch and SHA")

    latest = max(
        matching,
        key=lambda run: (str(run.get("created_at", "")), int(run.get("run_attempt") or 0)),
    )
    if latest.get("status") != "completed" or latest.get("conclusion") != "success":
        raise ValueError("the latest exact candidate workflow run did not succeed")
    run_id = latest.get("id")
    if not isinstance(run_id, int):
        raise ValueError("the exact candidate workflow run has no numeric ID")
    return run_id


def require_job_result(
    jobs_response: dict[str, Any],
    *,
    required_job: str,
    expected_run_id: int,
    expected_source_sha: str
) -> None:
    """Require a completed successful job with the named reusable-workflow suffix."""
    if len(expected_source_sha) != 40 or any(c not in "0123456789abcdef" for c in expected_source_sha):
        raise ValueError("the required candidate SHA is invalid")
    if jobs_response.get("run_id") not in (None, expected_run_id):
        raise ValueError("job results belong to a different workflow run")
    jobs = jobs_response.get("jobs")
    total_count = jobs_response.get("total_count")
    if not isinstance(jobs, list) or not jobs:
        raise ValueError("workflow run has no job results")
    if isinstance(total_count, int) and total_count > len(jobs):
        raise ValueError("workflow job results are incomplete")

    matching = [
        job
        for job in jobs
        if isinstance(job, dict)
        and isinstance(job.get("name"), str)
        and job["name"].split(" / ")[-1] == required_job
    ]
    if len(matching) != 1:
        raise ValueError("required workflow job is missing or ambiguous")
    job = matching[0]
    if job.get("run_id") != expected_run_id or job.get("head_sha") != expected_source_sha:
        raise ValueError("required job belongs to a different run or candidate")
    if job.get("status") != "completed" or job.get("conclusion") != "success":
        raise ValueError("required workflow job did not succeed")


def _digest(value: Any) -> str:
    if (
        not isinstance(value, str)
        or len(value) != 71
        or not value.startswith("sha256:")
        or any(c not in "0123456789abcdef" for c in value[7:])
    ):
        raise ValueError("invalid SHA256 digest")
    return value


def select_attestation_digest(index: dict[str, Any], platform_digest: str) -> str:
    """Find the BuildKit attestation bound to the qualified platform manifest."""
    _digest(platform_digest)
    descriptors = index.get("manifests")
    if not isinstance(descriptors, list):
        raise ValueError("image index has no provenance attestation")
    matches = []
    for descriptor in descriptors:
        if not isinstance(descriptor, dict):
            continue
        annotations = descriptor.get("annotations") or {}
        if (
            annotations.get("vnd.docker.reference.type") == "attestation-manifest"
            and annotations.get("vnd.docker.reference.digest") == platform_digest
        ):
            matches.append(_digest(descriptor.get("digest")))
    if len(matches) != 1:
        raise ValueError("expected one attestation for the platform manifest")
    return matches[0]


def verify_attestation_manifest(path: Path, expected_digest: str) -> None:
    """Check the referenced manifest digest and presence of a SLSA predicate."""
    import hashlib

    raw = path.read_bytes()
    if "sha256:" + hashlib.sha256(raw).hexdigest() != _digest(expected_digest):
        raise ValueError("attestation manifest digest mismatch")
    manifest = json.loads(raw)
    layers = manifest.get("layers")
    predicates = {"https://slsa.dev/provenance/v0.2", "https://slsa.dev/provenance/v1"}
    if not isinstance(layers, list) or not any(
        isinstance(layer, dict)
        and (layer.get("annotations") or {}).get("in-toto.io/predicate-type") in predicates
        for layer in layers
    ):
        raise ValueError("attestation has no SLSA provenance predicate")


def main() -> int:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command", required=True)

    resolve = subparsers.add_parser("resolve-run")
    resolve.add_argument("--runs", type=Path, required=True)
    resolve.add_argument("--workflow-path", required=True)
    resolve.add_argument("--workflow-name", required=True)
    resolve.add_argument("--workflow-id", type=int, required=True)
    resolve.add_argument("--repository", required=True)
    resolve.add_argument("--branch", required=True)
    resolve.add_argument("--source-sha", required=True)

    jobs = subparsers.add_parser("require-job")
    jobs.add_argument("--jobs", type=Path, required=True)
    jobs.add_argument("--required-job", required=True)
    jobs.add_argument("--run-id", type=int, required=True)
    jobs.add_argument("--source-sha", required=True)

    attestation = subparsers.add_parser("attestation-digest")
    attestation.add_argument("--index", type=Path, required=True)
    attestation.add_argument("--platform-digest", required=True)
    verify = subparsers.add_parser("verify-attestation")
    verify.add_argument("--manifest", type=Path, required=True)
    verify.add_argument("--digest", required=True)

    args = parser.parse_args()

    try:
        if args.command == "resolve-run":
            run_id = select_qualification_run(
                _read_json(args.runs),
                workflow_path=args.workflow_path,
                workflow_name=args.workflow_name,
                workflow_id=args.workflow_id,
                repository=args.repository,
                branch=args.branch,
                source_sha=args.source_sha,
            )
            print(run_id)
        elif args.command == "attestation-digest":
            print(select_attestation_digest(_read_json(args.index), args.platform_digest))
        elif args.command == "verify-attestation":
            verify_attestation_manifest(args.manifest, args.digest)
            print("provenance_manifest=verified")
        else:

            require_job_result(
                _read_json(args.jobs),
                required_job=args.required_job,
                expected_run_id=args.run_id,
                expected_source_sha=args.source_sha,
            )
            print(f"required_job={args.required_job} result=success run_id={args.run_id}")
    except ValueError as exc:
        print(f"::error::{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
