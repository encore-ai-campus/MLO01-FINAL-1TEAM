#!/usr/bin/env python3
"""Poll trusted GitHub-hosted release checks from an administrator-installed service."""

import json
import os
from pathlib import Path
import re
import stat
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from migrate_v21 import MIGRATIONS, apply, git_plan, run


REPO = "encore-ai-campus/MLO01-FINAL-1TEAM"
WORKFLOW = "database-cd.yml"
ROOT = Path("/opt/database/db-cd")


def github(path, **query):
    url = f"https://api.github.com/repos/{REPO}/{path}?{urlencode(query)}"
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "teamdev-db-cd"}
    with urlopen(Request(url, headers=headers), timeout=20) as response:
        return json.load(response)


def release(sha):
    runs = github(f"actions/workflows/{WORKFLOW}/runs", branch="dev", event="push",
                  head_sha=sha, per_page=10)["workflow_runs"]
    for item in runs:
        if (item["head_sha"] != sha or item["event"] != "push" or item["head_branch"] != "dev" or
                item["conclusion"] != "success" or item["status"] != "completed" or
                item["path"] != f".github/workflows/{WORKFLOW}" or
                item["head_repository"]["full_name"] != REPO or
                item["repository"]["full_name"] != REPO):
            continue
        jobs = github(f"actions/runs/{item['id']}/attempts/{item['run_attempt']}/jobs")["jobs"]
        if any(job["name"] == "Verify development migration release" and
               job["conclusion"] == "success" and job["head_sha"] == sha for job in jobs):
            return item["id"]
    return None


def protected_dev():
    rules = {rule["type"]: rule.get("parameters", {}) for rule in github("rules/branches/dev")}
    contexts = {item["context"] for item in
                rules.get("required_status_checks", {}).get("required_status_checks", [])}
    return (rules.get("pull_request", {}).get("required_approving_review_count", 0) >= 1 and
            "non_fast_forward" in rules and "deletion" in rules and
            "Verify versioned DB migrations" in contexts)


def main():
    enabled = ROOT / "enabled"
    if not enabled.exists():
        print("Team development DB automation is disabled")
        return
    info = enabled.lstat()
    if os.geteuid() != 0 or info.st_uid != 0 or not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
        raise SystemExit("Expected a private administrator-owned enable file")
    if enabled.read_text() != "rag_v21_teamdev\n":
        raise SystemExit("Invalid development target in enable file")
    repository = ROOT / "repo.git"
    git = ["git", "-C", str(repository)]
    run(git + ["fetch", "--no-tags", f"https://github.com/{REPO}.git",
               "refs/heads/dev:refs/remotes/origin/dev"])
    dev_sha = run(git + ["rev-parse", "refs/remotes/origin/dev"]).decode().strip()
    plan = git_plan(repository, dev_sha)
    if not plan:
        print("No versioned migrations on dev")
        return
    if not protected_dev():
        raise SystemExit("The required dev ruleset is not enforced")
    sha = run(git + ["log", "-1", "--first-parent", "--format=%H", dev_sha, "--", MIGRATIONS]).decode().strip()
    if re.fullmatch(r"[0-9a-f]{40}", sha) and (run_id := release(sha)):
        print(f"Verified release workflow {run_id}, commit {sha}", flush=True)
        apply("rag-postgres", "rag_v21_teamdev", ROOT / "state", plan, sha)
    else:
        print("No successful release matching the current dev migration plan")


if __name__ == "__main__":
    main()
