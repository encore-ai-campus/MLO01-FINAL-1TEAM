"""Build the initial DB01 v2.2 release documents without connecting to DB01."""

import argparse
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
import subprocess
import sys
import time

from .contract import GitHubAttestations, InvalidRelease, REPO, read_authorization, require_eligible


DATABASE_TOOLS = Path(__file__).resolve().parents[1] / "database"
sys.path.insert(0, str(DATABASE_TOOLS))
from release_policy import TEAM_V22, ReviewedTeamdevV22Release


ENVIRONMENT = "teamdev-db-v22-execution"
REVALIDATION_JOB = "Revalidate the previously merged v2.2 and v2.3 batch"
MIGRATION_CD_JOB = "Verify development migration release"
CI_JOB = "Verify versioned DB migrations"
ACTIVE_STATES = {"requested", "waiting", "pending", "queued", "in_progress"}
CHECK_TIMEOUT = 900
DISCOVERY_TIMEOUT = 60
POLL_INTERVAL = 15
API_TIMEOUT = 30


def github(path, *, timeout=API_TIMEOUT):
    result = subprocess.run(
        ["gh", "api", f"repos/{REPO}/{path}"],
        check=True, capture_output=True, timeout=timeout,
    )
    return json.loads(result.stdout)


def _remaining(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise InvalidRelease("DB checks timed out")
    return remaining


def _github_before(path, deadline):
    # Only retry a timed-out read. Never replay an approval or publication.
    for attempt in range(2):
        budget = _remaining(deadline)
        try:
            response = github(path, timeout=min(API_TIMEOUT, budget))
        except subprocess.TimeoutExpired as error:
            if attempt or budget <= API_TIMEOUT or _remaining(deadline) < 1:
                raise InvalidRelease(f"DB checks timed out querying {path}") from error
            continue
        _remaining(deadline)
        return response


def require_current_dev(sha, *, deadline=None):
    branch = github("branches/dev") if deadline is None else _github_before("branches/dev", deadline)
    if branch["commit"]["sha"] != sha or branch["protected"] is not True:
        raise InvalidRelease("expected the current protected dev commit")


def require_release_run(sha, run_id, workflows=("release.yml", "release-approval.yml")):
    if not run_id.isascii() or not run_id.isdecimal():
        raise InvalidRelease("invalid GitHub Actions run ID")
    run = github(f"actions/runs/{run_id}")
    if (run["run_attempt"] != 1 or run["head_sha"] != sha or run["head_branch"] != "dev"
            or run["event"] not in {"push", "workflow_dispatch"}
            or run["head_repository"]["full_name"] != REPO or run["repository"]["full_name"] != REPO
            or run["path"].split("@", 1)[0] not in {
                f".github/workflows/{workflow}" for workflow in workflows
            }):
        raise InvalidRelease("expected a first-attempt release workflow on protected dev")
    return run


class ChecksPending(InvalidRelease):
    """Only a missing push run or an active check can advance by polling."""

    def __init__(self, messages, *, missing):
        super().__init__(", ".join(messages))
        self.missing = missing


def _items(response, key):
    # Never select a success from a truncated or ambiguous response.
    items = response.get(key) if isinstance(response, dict) else None
    if (not isinstance(items, list) or type(response.get("total_count")) is not int
            or response["total_count"] != len(items) or not all(isinstance(item, dict) for item in items)):
        raise InvalidRelease(f"malformed or incomplete GitHub {key}")
    return items


def _active(item, label):
    status = item.get("status")
    if isinstance(status, str) and status in ACTIVE_STATES and "conclusion" in item and item["conclusion"] is None:
        return True
    if status != "completed" or item.get("conclusion") != "success":
        raise InvalidRelease(f"{label} cannot release ({status}, {item.get('conclusion')})")
    return False


def _workflow_run(run, workflow, sha):
    if not isinstance(run, dict):
        raise InvalidRelease(f"malformed {workflow} run")
    run_id, attempt = run.get("id"), run.get("run_attempt")
    if (type(run_id) is not int or run_id < 1 or type(attempt) is not int or attempt < 1
            or run.get("path") != f".github/workflows/{workflow}" or run.get("event") != "push"
            or run.get("head_sha") != sha or run.get("head_branch") != "dev"
            or not all(isinstance(run.get(key), dict) and run[key].get("full_name") == REPO
                       for key in ("repository", "head_repository"))):
        raise InvalidRelease(f"unexpected {workflow} push for dev {sha}")
    return run_id, attempt


def _push_runs(workflow, sha, deadline):
    return _items(_github_before(
        f"actions/workflows/{workflow}/runs?branch=dev&event=push&head_sha={sha}&per_page=10", deadline,
    ), "workflow_runs")


def first_dev_push(revisions):
    """Locate a push boundary, never search for a passing conclusion."""
    deadline = time.monotonic() + CHECK_TIMEOUT
    for sha in revisions[:-1]:
        # Only two complete, empty run lists can identify an intermediate
        # commit. Even one visible run requires full checks on that SHA.
        for workflow in ("database-cd.yml", "database-ci.yml"):
            runs = _push_runs(workflow, sha, deadline)
            if runs:
                if len(runs) != 1:
                    raise InvalidRelease(f"ambiguous {workflow} runs for dev {sha}")
                _workflow_run(runs[0], workflow, sha)
                return sha
    # The manifest itself must have a push. Its CI and actual rehearsal are
    # checked below by require_migration_checks, including the latest attempt.
    return revisions[-1]


def _check_migration_attempts(sha, cd_job, deadline, reruns, dev_sha):
    pending = []
    missing = False
    checked = []
    # Inspect both workflows even while one is running so a terminal failure wins.
    for workflow, name in (("database-ci.yml", CI_JOB), ("database-cd.yml", cd_job)):
        if workflow in reruns:
            run = reruns[workflow]
        else:
            runs = _push_runs(workflow, sha, deadline)
            if not runs:
                pending.append(f"{workflow} push not visible")
                missing = True
                continue
            if len(runs) != 1:
                raise InvalidRelease(f"ambiguous {workflow} runs for dev {sha}")
            run = runs[0]
        run_id, attempt = _workflow_run(run, workflow, sha)
        label = f"{workflow} run {run_id} attempt {attempt}"
        active = _active(run, label)
        jobs = _items(_github_before(
            f"actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100", deadline,
        ), "jobs")
        if any(not isinstance(job.get("name"), str) or not job["name"] for job in jobs):
            raise InvalidRelease(f"{label} malformed job name")
        matches = [job for job in jobs if job["name"] == name]
        if not matches and active:
            pending.append(f"{label} waiting for {name}")
            continue
        if len(matches) != 1:
            raise InvalidRelease(f"{label} missing or ambiguous job {name}")
        job = matches[0]
        if (job.get("head_sha") != sha or job.get("head_branch") != "dev"
                or type(job.get("run_id")) is not int or job["run_id"] != run_id
                or type(job.get("run_attempt")) is not int or job["run_attempt"] != attempt):
            raise InvalidRelease(f"{label} mismatched job {name}")
        job_active = _active(job, f"{label} job {name}")
        if active:
            pending.append(f"{label} {run['status']}, {name} {job['status']}")
        elif job_active:
            raise InvalidRelease(f"{label} completed with unfinished job {name}")
        else:
            checked.append((workflow, run_id, attempt))
    if pending:
        raise ChecksPending(pending, missing=missing)

    require_current_dev(dev_sha, deadline=deadline)
    # Attempt-specific jobs remain successful after a rerun. After reading both
    # sets of jobs, ask for each run's current attempt and never reuse stale jobs.
    reruns = {}
    for workflow, run_id, attempt in checked:
        latest = _github_before(f"actions/runs/{run_id}", deadline)
        latest_id, latest_attempt = _workflow_run(latest, workflow, sha)
        label = f"{workflow} run {run_id} attempt {latest_attempt}"
        if latest_id != run_id or latest_attempt < attempt:
            raise InvalidRelease(f"{label} inconsistent latest run")
        if _active(latest, label):
            pending.append(f"{label} {latest['status']}")
        if latest_attempt != attempt:
            reruns[workflow] = latest
    if pending:
        raise ChecksPending(pending, missing=False)
    return reruns


def require_migration_checks(sha, *, cd_job=REVALIDATION_JOB, deadline=None, dev_sha=None):
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise InvalidRelease("invalid migration check SHA")
    if deadline is None:
        deadline = time.monotonic() + CHECK_TIMEOUT
    dev_sha = sha if dev_sha is None else dev_sha
    reruns = _check_migration_attempts(sha, cd_job, deadline, {}, dev_sha)
    while reruns:
        reruns = _check_migration_attempts(sha, cd_job, deadline, reruns, dev_sha)
    _remaining(deadline)


def write_release_document(sha, output, document, *, cd_job=REVALIDATION_JOB):
    require_migration_checks(sha, cd_job=cd_job)
    output.write_bytes(document)


def reviewer_policy():
    environment = github(f"environments/{ENVIRONMENT}")
    rules = [rule for rule in environment["protection_rules"] if rule["type"] == "required_reviewers"]
    if (environment["name"] != ENVIRONMENT or environment.get("can_admins_bypass") is not False
            or environment["deployment_branch_policy"] != {
                "protected_branches": False, "custom_branch_policies": True,
            } or len(rules) != 1 or rules[0].get("prevent_self_review") is not True):
        raise InvalidRelease("environment must require independent review with admin bypass disabled")
    branches = github(f"environments/{ENVIRONMENT}/deployment-branch-policies?per_page=100")
    if branches["total_count"] != 1 or [(rule["type"], rule["name"])
                                        for rule in branches["branch_policies"]] != [("branch", "dev")]:
        raise InvalidRelease("execution environment must allow only the dev branch")
    users = {reviewer["reviewer"]["id"] for reviewer in rules[0]["reviewers"] if reviewer["type"] == "User"}
    if not users:
        raise InvalidRelease("execution environment must name an authorized reviewer")
    return environment["id"], users


def require_review(run):
    environment_id, reviewers = reviewer_policy()
    requesters = {run["actor"]["id"], run["triggering_actor"]["id"]}
    reviews = github(f"actions/runs/{run['id']}/approvals")
    decisions = [review for review in reviews
                 if any(item["id"] == environment_id for item in review["environments"])]
    if (len(decisions) != 1 or decisions[0]["state"] != "approved"
            or decisions[0]["user"]["id"] not in reviewers - requesters):
        raise InvalidRelease("no independent execution approval was recorded for this run")


def encode(document):
    return (json.dumps(document, sort_keys=True, separators=(",", ":")) + "\n").encode()


def manifest_bytes(sha):
    return encode({
        "schema_version": 1, "environment": "teamdev", "risk": "high",
        "sequence": 1, "previous_manifest_sha256": None, "source_sha": sha,
        "targets": [{
            "service": "DB01", "provides": ["rag-v2.2"], "requires": [],
            "artifact": {"migrations": [{"version": version, "path": path, "sha256": digest}
                                        for version, path, digest in TEAM_V22]},
        }],
    })


def verify_revalidation(raw, evidence):
    # Reuse the exact revalidation contract for the frozen v2.2/v2.3 pair.
    return ReviewedTeamdevV22Release(raw, evidence, None, {}, None).manifest


def authorization_bytes(manifest, now, *, sequence=1):
    now = now.replace(microsecond=0)
    return encode({
        "schema_version": 1, "environment": "teamdev", "sequence": sequence,
        "manifest_sha256": manifest.digest, "service": "DB01", "mode": "independent",
        "decision": "deploy", "issued_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "expires_at": (now + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ"),
    })


def verified_documents(raw, evidence, approval, sha, *, now):
    manifest = verify_revalidation(raw, evidence)
    if manifest.source_sha != sha or raw != manifest_bytes(sha):
        raise InvalidRelease("unexpected v2.2 release for the protected dev commit")
    authorization = read_authorization(approval, GitHubAttestations(), source_sha=sha)
    if authorization.sequence != 1:
        raise InvalidRelease("unexpected sequence for the initial v2.2 approval")
    require_eligible(manifest, "DB01", authorization, {}, observed_at=now, now=now)
    return manifest, authorization


def wait_for_migration_checks(sha):
    started = time.monotonic()
    deadline = started + CHECK_TIMEOUT
    poll_deadline = deadline
    while True:
        try:
            require_migration_checks(sha, deadline=poll_deadline)
        except ChecksPending as pending:
            poll_deadline = started + DISCOVERY_TIMEOUT if pending.missing else deadline
            elapsed = time.monotonic() - started
            print(f"DB checks for dev {sha} ({elapsed:.0f}s/{poll_deadline - started:.0f}s): {pending}", flush=True)
            time.sleep(min(POLL_INTERVAL, _remaining(poll_deadline)))
            require_current_dev(sha, deadline=poll_deadline)
        else:
            _remaining(poll_deadline)
            return


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("manifest", "preflight", "authorization", "verify", "check-publication"))
    parser.add_argument("evidence", type=Path, nargs="?")
    parser.add_argument("output", type=Path, nargs="?")
    parser.add_argument("--migration-push", action="store_true", help="check the CD job for a new migration batch")
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--source-sha")
    args = parser.parse_args()
    if args.mode == "check-publication":
        if args.migration_push:
            from .db01 import require_checks
            require_checks(os.environ["GITHUB_SHA"])
        else:
            require_migration_checks(os.environ["GITHUB_SHA"])
        return
    if args.evidence is None or args.output is None:
        parser.error(f"{args.mode} requires evidence and output paths")
    if args.mode == "verify":
        if args.manifest is None or args.source_sha is None:
            parser.error("verify requires --manifest and --source-sha")
        require_current_dev(args.source_sha)
        manifest, authorization = verified_documents(
            args.manifest.read_bytes(), args.evidence.read_bytes(), args.output.read_bytes(),
            args.source_sha, now=datetime.now(timezone.utc),
        )
        print(f"Verified DB01 v2.2 manifest {manifest.digest}; approval expires {authorization.expires_at.isoformat()}")
        return
    sha = os.environ["GITHUB_SHA"]
    run = require_release_run(sha, os.environ["GITHUB_RUN_ID"])
    expected_workflow = "release.yml" if args.mode == "manifest" else "release-approval.yml"
    if run["path"].split("@", 1)[0] != f".github/workflows/{expected_workflow}":
        raise InvalidRelease("release operation is running in the wrong workflow")
    require_current_dev(sha)
    raw = manifest_bytes(sha)
    evidence = args.evidence.read_bytes()
    if args.mode == "manifest":
        wait_for_migration_checks(sha)
        GitHubAttestations().verify(evidence, "db-revalidation", source_sha=sha)
        write_release_document(sha, args.output, raw)
        return
    if args.mode == "preflight":
        reviewer_policy()
        manifest = verify_revalidation(raw, evidence)
        summary = f"Review DB01 rag_v21_teamdev, v2.2 only, dev {sha}, manifest SHA-256 {manifest.digest}"
        print(summary)
        with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as handle:
            print(summary, file=handle)
        return
    require_review(run)
    manifest = verify_revalidation(raw, evidence)
    write_release_document(sha, args.output, authorization_bytes(manifest, datetime.now(timezone.utc)))


if __name__ == "__main__":
    main()
