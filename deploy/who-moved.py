#!/usr/bin/env python3
"""who-moved — optional check that only the approver moved the deploy branch.

The deploy branch (DEPLOY_BRANCH, default n3ppy) is the deployed state: when it
moves, the host deploys it. With branch protection on GitHub that is enough.
Without it, anyone with write access (the agent's bot account included) could
move the branch. When REBORN_APPROVER is set, the runner asks this script first:
every move of the branch since the last deployed commit must have been made by
the approver: a PR they merged, or a push of their own.

    who-moved.py <branch> <tip> <deployed>
        exit 0   every move from <deployed> to <tip> was the approver's
             10  GitHub has no record of <tip> yet (it can lag); ask again
             20  someone else moved it, or the history can't be traced
              1  could not ask GitHub (retry later)

Runs on the HOST, stdlib only. Reads GITHUB_PAT and REBORN_APPROVER from the
environment; the repo is GITHUB_REPO if set, else parsed from `origin`.
Uses GitHub's repository activity API, which records who pushed, merged or
force-pushed each ref.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable

OK, PENDING, REFUSED, ERROR = 0, 10, 20, 1
ZERO = "0" * 40
# GITHUB_API is for tests (test_runner.sh serves canned activity locally).
API = os.environ.get("GITHUB_API", "https://api.github.com")


# ---------------------------------------------------------------------------
# The decision — pure, so it is testable without GitHub (test_who_moved.py)
# ---------------------------------------------------------------------------

def decide(activities: list[dict], tip: str, approver: str,
           settled: Callable[[str], bool]) -> tuple[int, str]:
    """Walk the branch's moves back from <tip> until one starts at a commit
    that is already deployed (settled), checking who made each.

    activities: the branch's activity records, newest first.
    settled(sha): True if sha is the deployed commit or an ancestor of it.
    """
    if not approver:
        return REFUSED, "REBORN_APPROVER is not set"
    approver_l = approver.lower()

    # Newest record wins if a ref returned to the same commit twice.
    by_after: dict[str, dict] = {}
    for a in activities:
        by_after.setdefault(a.get("after", ""), a)

    want, first = tip, True
    for _ in range(len(activities) + 1):
        act = by_after.get(want)
        if act is None:
            if first:
                return PENDING, f"GitHub has no activity record for {tip[:7]} yet"
            return REFUSED, (f"cannot trace the branch from {tip[:7]} back to the deployed commit "
                             f"(no record of how {want[:7]} got there)")
        first = False
        actor = ((act.get("actor") or {}).get("login") or "")
        kind = act.get("activity_type", "move")
        if actor.lower() != approver_l:
            who = actor or "an unknown actor"
            return REFUSED, f"{kind} to {want[:7]} was made by {who}, not {approver}"
        before = act.get("before") or ZERO
        if before == ZERO or settled(before):
            return OK, f"every move up to {tip[:7]} was made by {approver}"
        want = before
    return REFUSED, "branch history loops — refusing"


# ---------------------------------------------------------------------------
# GitHub and git
# ---------------------------------------------------------------------------

def repo_slug() -> str:
    if os.environ.get("GITHUB_REPO"):
        return os.environ["GITHUB_REPO"]
    url = subprocess.check_output(["git", "config", "--get", "remote.origin.url"], text=True).strip()
    m = re.search(r"github\.com[:/]([^/]+/[^/]+?)(?:\.git)?/?$", url)
    if not m:
        raise SystemExit(f"who-moved: origin ({url}) is not a GitHub repo — set GITHUB_REPO=owner/name, "
                         f"or unset REBORN_APPROVER to skip this check")
    return m.group(1)


def activities_for(repo: str, branch: str) -> list[dict]:
    query = urllib.parse.urlencode({"ref": branch, "per_page": 100, "direction": "desc"})
    req = urllib.request.Request(
        f"{API}/repos/{repo}/activity?{query}",
        headers={
            "Authorization": "Bearer " + os.environ.get("GITHUB_PAT", ""),
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "n3ppy-who-moved",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.load(resp)
    if not isinstance(data, list):
        raise ValueError(f"unexpected response: {str(data)[:200]}")
    return data


def is_settled(deployed: str) -> Callable[[str], bool]:
    def settled(sha: str) -> bool:
        if sha == deployed:
            return True
        # Fails (False) for commits this clone doesn't have, e.g. force-pushed away.
        return subprocess.run(["git", "merge-base", "--is-ancestor", sha, deployed],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
    return settled


def main(argv: list[str]) -> int:
    if len(argv) != 4:
        print(__doc__.split("\n\n")[2], file=sys.stderr)
        return 2
    branch, tip, deployed = argv[1:]
    approver = os.environ.get("REBORN_APPROVER", "")
    try:
        repo = repo_slug()
        acts = activities_for(repo, branch)
    except urllib.error.HTTPError as e:
        print(f"who-moved: GitHub refused the activity lookup ({e.code}): "
              f"{e.read().decode(errors='replace')[:200]}")
        return ERROR
    except (urllib.error.URLError, OSError, ValueError) as e:
        print(f"who-moved: could not ask GitHub: {e}")
        return ERROR
    code, reason = decide(acts, tip, approver, is_settled(deployed))
    print(f"who-moved: {reason}")
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv))
