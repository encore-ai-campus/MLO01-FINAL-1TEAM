"""Require the same protected dev push's APP rehearsals before GHCR login."""
import json
import os
import re
import subprocess
import time
from collections import Counter
from urllib.parse import urlencode


WORKFLOW = ".github/workflows/app-ci.yml"
REQUIRED = ("scope", "upgrade", "legacy (v2.1)", "legacy (v2.2)", "validate")


def get(path):
    raw = subprocess.check_output(
        ["gh", "api", "--hostname", "github.com", "repos/{owner}/{repo}/actions/" + path],
        timeout=20,
    )
    return json.loads(raw)


def require(condition, message):
    if not condition:
        raise SystemExit("APP publication blocked: " + message)


def check(repo, sha, fetch=get):
    query = urlencode(dict(branch="dev", event="push", head_sha=sha, per_page=2))
    data = fetch("workflows/app-ci.yml/runs?" + query)
    runs = data["workflow_runs"]
    if data["total_count"] == 0 and not runs:
        return None
    require(data["total_count"] == len(runs) == 1, "ambiguous APP CI run")
    run = runs[0]
    require(run["path"] == WORKFLOW and run["event"] == "push"
            and run["head_branch"] == "dev" and run["head_sha"] == sha
            and run["head_repository"]["full_name"] == run["repository"]["full_name"] == repo,
            "wrong workflow, source or revision")
    if run["status"] != "completed":
        return None
    require(run["conclusion"] == "success", "unsuccessful APP CI")
    run_id, attempt = run["id"], run["run_attempt"]
    path = f"runs/{run_id}"
    page = fetch(f"{path}/attempts/{attempt}/jobs?per_page=100")
    jobs = page["jobs"]
    require(page["total_count"] == len(jobs), "incomplete job list")
    selected = [j for j in jobs if j["name"] in REQUIRED]
    require(Counter(j["name"] for j in selected) == Counter(REQUIRED),
            "missing or duplicate APP rehearsal")
    for job in selected:
        require(job["run_id"] == run_id and job["run_attempt"] == attempt
                and job["head_sha"] == sha and job["status"] == "completed"
                and job["conclusion"] == "success", f"invalid result for {job['name']}")
    # Fail closed if a retry started while we were reading the previous attempt.
    current = fetch(path)
    require(all(current[key] == run[key] for key in
                ("id", "run_attempt", "head_sha", "status", "conclusion")),
            "APP CI changed during verification")
    return run_id, attempt


def wait(repo, sha, probe=check, pause=time.sleep):
    require(re.fullmatch("[a-f0-9]{40}", sha), "invalid commit")
    for delay in (0, 10, 20, 30, 40, 60, 60, 60, 60, 60, 60, 60):
        if delay:
            pause(delay)
        result = probe(repo, sha)
        if result:
            print(f"APP CI passed for {sha}: run {result[0]}, attempt {result[1]}")
            return
    raise SystemExit("APP publication blocked: APP CI missing or still pending")


if __name__ == "__main__":
    wait(os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_SHA"])
