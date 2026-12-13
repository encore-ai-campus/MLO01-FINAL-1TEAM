"""Measure completed manual DB01 v2.3 workflows using read-only GitHub job metadata."""

import argparse
import json
import re
import subprocess
from datetime import datetime

from .contract import REPO, WORKFLOWS


STAGES = {
    "manifest": ("publish",),
    "authorization": ("preflight", "authorize"),
    "receipt": ("preflight", "issue"),
}


def github(path):
    result = subprocess.run(
        ["gh", "api", "--hostname", "github.com", "--method", "GET", f"repos/{REPO}/{path}"],
        capture_output=True, check=True, timeout=30,
    )
    return json.loads(result.stdout)


def completed(item, sha):
    return (item["head_sha"] == sha and item["head_branch"] == "dev"
            and type(item["run_attempt"]) is int and item["run_attempt"] == 1
            and item["status"] == "completed" and item["conclusion"] == "success")


def intervals(run_ids):
    if (len(run_ids) != len(STAGES) or len(set(run_ids)) != len(STAGES)
            or any(not re.fullmatch("[1-9][0-9]{0,18}", value) for value in run_ids)):
        raise ValueError("expected three distinct numeric run IDs")
    # Check current protection without requiring historical runs to match today's tip.
    if github("branches/dev")["protected"] is not True:
        raise ValueError("dev is not protected")
    sha = None
    for stage, value in zip(STAGES, run_ids, strict=True):
        base = f"actions/runs/{value}"
        run = github(base)
        if sha is None:
            sha = run["head_sha"]
        if (not re.fullmatch("[0-9a-f]{40}", sha) or not completed(run, sha)
                or run["id"] != int(value) or run["event"] != "workflow_dispatch"
                or run["path"] != f".github/workflows/{WORKFLOWS[stage]}"
                or run["repository"]["full_name"] != REPO or run["head_repository"]["full_name"] != REPO):
            raise ValueError("unexpected release run")
        page = github(f"{base}/attempts/1/jobs?per_page=100")
        jobs = page["jobs"]
        expected = STAGES[stage]
        if (not isinstance(jobs, list) or page["total_count"] != len(jobs)
                or sorted(job["name"] for job in jobs) != sorted(expected)):
            raise ValueError("incomplete or ambiguous job list")
        by_name = {job["name"]: job for job in jobs}
        for name in expected:
            job = by_name[name]
            if job["run_id"] != run["id"] or not completed(job, sha):
                raise ValueError("unexpected release job")
            start, end = (datetime.strptime(job[key], "%Y-%m-%dT%H:%M:%SZ")
                          for key in ("started_at", "completed_at"))
            yield f"{stage}/{name}", start, end


def report(run_ids):
    rows = ["GitHub job timestamps only. No verification of approvals, artifacts or DB01 state."]
    previous = None
    active = gaps = 0
    for label, start, end in intervals(run_ids):
        if end < start or (previous is not None and start < previous):
            raise ValueError("overlapping or reversed job intervals")
        if previous is not None:
            gap = int((start - previous).total_seconds())
            rows.append(f"  Unattributed gap: {gap}s")
            gaps += gap
        seconds = int((end - start).total_seconds())
        rows.append(f"{label}: {seconds}s")
        active += seconds
        previous = end
    rows.append(f"Elapsed {active + gaps}s | Jobs {active}s | Unattributed {gaps}s")
    return "\n".join(rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for stage in STAGES:
        parser.add_argument(stage, metavar=f"{stage.upper()}_RUN_ID")
    args = parser.parse_args()
    try:
        print(report([getattr(args, stage) for stage in STAGES]))
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        parser.error("Check GitHub read access, dev protection and the three completed v2.3 run IDs.")


if __name__ == "__main__":
    main()
