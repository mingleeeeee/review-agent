"""Read-only GitHub access through the gh CLI.

The token (TARGET_REPO_TOKEN) should be a fine-grained PAT with read-only
Contents / Pull requests / Metadata on the target repo, so even a mistake here
cannot merge, approve or push.
"""
from __future__ import annotations

import json
import subprocess

PR_FIELDS = "number,title,author,url,headRefOid,headRefName,baseRefName,updatedAt,state,isDraft,reviewDecision,additions,deletions,changedFiles"


class GitHubError(Exception):
    pass


def _gh(args: list[str], env: dict) -> str:
    p = subprocess.run(["gh", *args], capture_output=True, text=True, env=env, timeout=120)
    if p.returncode != 0:
        raise GitHubError(f"gh {' '.join(args[:3])}: {p.stderr.strip()[:300]}")
    return p.stdout


def search_prs(repo: str, query: str, env: dict) -> list[dict]:
    out = _gh(["pr", "list", "--repo", repo, "--search", query, "--limit", "300", "--json", PR_FIELDS], env)
    return json.loads(out or "[]")


def pr_files(repo: str, number: int, env: dict) -> list[str]:
    """Paths the PR touches (added, changed or deleted)."""
    return [l.strip() for l in _gh(["pr", "diff", str(number), "--repo", repo, "--name-only"], env).splitlines() if l.strip()]


def view_pr(repo: str, number: int, env: dict, strict: bool = False) -> dict | None:
    """strict=True raises GitHubError (with gh's message) instead of returning None."""
    try:
        return json.loads(_gh(["pr", "view", str(number), "--repo", repo, "--json", PR_FIELDS], env))
    except GitHubError:
        if strict:
            raise
        return None  # e.g. '#123' in Slack was an issue, not a PR
