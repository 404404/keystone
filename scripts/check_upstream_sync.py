#!/usr/bin/env python3
"""Read-only upstream divergence audit. Never executes code from upstream."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import urllib.error
import urllib.request
from pathlib import Path

UPSTREAM = "seeARMS/keystone"
TOPICS = re.compile(r"\b(gpu|openvino|yolox|onvif|rtsp|relay|watchdog|profile|timestamp)\b", re.I)
WATCHED_ITEMS = (438, 505, 536)


def git(*args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(["git", *args], capture_output=True, check=False)


def git_text(*args: str) -> str:
    result = git(*args)
    if result.returncode:
        raise RuntimeError("git operation failed")
    return result.stdout.decode("utf-8", errors="strict").strip()


def safe_paths(data: bytes) -> list[str]:
    paths = data.decode("utf-8", errors="replace").split("\0")
    return sorted(
        {
            path
            for path in paths
            if re.fullmatch(r"[A-Za-z0-9_./-]{1,160}", path)
            and not any(len(part) > 48 or part in {".", ".."} for part in path.split("/"))
            and not path.startswith("/")
        }
    )


def relevant_pulls(items: list[dict]) -> list[int]:
    return sorted(
        {
            item["number"]
            for item in items
            if type(item.get("number")) is int and TOPICS.search(str(item.get("title", "")))
        }
    )


def api(path: str) -> object:
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "keystone-upstream-audit"}
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(f"https://api.github.com/{path}", headers=headers)
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def github_metadata(upstream_commits: list[str]) -> dict:
    """Read public metadata only. Bound scans and report when a scan is incomplete."""
    repo = api(f"repos/{UPSTREAM}")
    release = api(f"repos/{UPSTREAM}/releases/latest")
    pulls = api(f"repos/{UPSTREAM}/pulls?state=open&per_page=100")
    if (
        not isinstance(repo, dict)
        or not isinstance(pulls, list)
        or not all(isinstance(p, dict) for p in pulls)
    ):
        raise ValueError("invalid GitHub metadata")
    default = repo.get("default_branch")
    if not isinstance(default, str) or not re.fullmatch(r"[A-Za-z0-9_./-]{1,100}", default):
        raise ValueError("invalid default branch")
    tag = release.get("tag_name") if isinstance(release, dict) else None
    commits = set(upstream_commits)
    merged = []
    truncated = False
    for page in range(1, 4):
        items = api(
            f"repos/{UPSTREAM}/pulls?state=closed&sort=updated&direction=desc&per_page=100&page={page}"
        )
        if not isinstance(items, list) or not all(isinstance(p, dict) for p in items):
            raise ValueError("invalid pull request list")
        for item in items:
            if (
                type(item.get("number")) is int
                and item.get("merged_at")
                and isinstance(item.get("merge_commit_sha"), str)
                and item.get("merge_commit_sha") in commits
            ):
                merged.append(item["number"])
        if len(items) < 100:
            break
        truncated = page == 3
    watched = {}
    for number in WATCHED_ITEMS:
        item = api(f"repos/{UPSTREAM}/issues/{number}")
        if not isinstance(item, dict) or item.get("state") not in {"open", "closed"}:
            raise ValueError("invalid watched item")
        state = {"state": item["state"], "is_pull_request": "pull_request" in item}
        if state["is_pull_request"]:
            pr = api(f"repos/{UPSTREAM}/pulls/{number}")
            if not isinstance(pr, dict):
                raise ValueError("invalid watched pull request")
            state["merged"] = bool(pr.get("merged_at"))
        watched[str(number)] = state
    return {
        "upstream_default_branch": default,
        "latest_release": tag
        if isinstance(tag, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", tag)
        else None,
        "related_open_prs": relevant_pulls(pulls),
        "open_pr_scan_limited_to_first_100": len(pulls) == 100,
        "new_merged_prs": sorted(set(merged)),
        "merged_pr_scan_truncated": truncated,
        "watched_items": watched,
    }


def audit(personal: str, upstream: str) -> dict:
    base = git_text("merge-base", personal, upstream)
    counts = git_text("rev-list", "--left-right", "--count", f"{personal}...{upstream}").split()
    left = git("diff", "--name-only", "-z", base, personal)
    right = git("diff", "--name-only", "-z", base, upstream)
    if left.returncode or right.returncode:
        raise RuntimeError("diff failed")
    personal_files, upstream_files = safe_paths(left.stdout), safe_paths(right.stdout)
    commits = git_text("rev-list", "--max-count=200", f"{personal}..{upstream}").splitlines()
    merged = git("merge-tree", "--write-tree", personal, upstream)
    if merged.returncode not in (0, 1):
        raise RuntimeError("merge analysis failed")
    return {
        "personal_sha": git_text("rev-parse", personal),
        "upstream_sha": git_text("rev-parse", upstream),
        "merge_base": base,
        "personal_only_commits": int(counts[0]),
        "upstream_only_commits": int(counts[1]),
        "upstream_commit_shas": commits,
        "commit_list_truncated": int(counts[1]) > len(commits),
        "upstream_changed_files": upstream_files,
        "shared_changed_files": sorted(set(personal_files) & set(upstream_files)),
        "textual_merge_conflicts": merged.returncode == 1,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--personal", default="origin/develop")
    parser.add_argument("--upstream", default="upstream/main")
    parser.add_argument("--github", action="store_true")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        result = audit(args.personal, args.upstream)
        if args.github:
            result.update(github_metadata(result["upstream_commit_shas"]))
        args.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    except (OSError, ValueError, RuntimeError, urllib.error.URLError):
        # Never emit subprocess output, request headers, or exception text.
        print("Upstream audit failed. Check reference availability and API access.")
        return 1
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as stream:
            stream.write(
                "## Upstream audit\n\n"
                f"- Personal-only commits: {result['personal_only_commits']}\n"
                f"- Upstream-only commits: {result['upstream_only_commits']}\n"
                f"- Shared changed files: {len(result['shared_changed_files'])}\n"
                f"- Textual conflicts: {result['textual_merge_conflicts']}\n"
                f"- Latest release: {result.get('latest_release') or 'unknown'}\n"
                f"- Related open PRs: {result.get('related_open_prs', [])}\n"
                f"- New merged PRs: {result.get('new_merged_prs', [])}\n"
                f"- Watched items: {result.get('watched_items', {})}\n"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
