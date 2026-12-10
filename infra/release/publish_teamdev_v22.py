"""Build the initial DB01 v2.2 release documents without connecting to DB01."""

import argparse
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
import subprocess
import sys
import time

from .contract import GitHubAttestations, InvalidRelease, REPO, read_authorization, require_eligible


DATABASE_TOOLS = Path(__file__).resolve().parents[1] / "database"
sys.path.insert(0, str(DATABASE_TOOLS))
from release_policy import TEAM_V22, ReviewedTeamdevV22Release


ENVIRONMENT = "teamdev-db-v22-execution"
REVALIDATION_JOB = "Revalidate the previously merged v2.2 and v2.3 batch"
CI_JOB = "Verify versioned DB migrations"


def github(path):
    result = subprocess.run(
        ["gh", "api", f"repos/{REPO}/{path}"],
        check=True, capture_output=True, timeout=30,
    )
    return json.loads(result.stdout)


def require_current_dev(sha):
    branch = github("branches/dev")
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


def require_migration_checks(sha, *, cd_job=REVALIDATION_JOB):
    checks = {"database-ci.yml": CI_JOB, "database-cd.yml": cd_job}
    for workflow, name in checks.items():
        runs = github(f"actions/workflows/{workflow}/runs?branch=dev&event=push&head_sha={sha}&per_page=10")
        for run in runs["workflow_runs"]:
            if (run["head_sha"] != sha or run["head_branch"] != "dev" or run["event"] != "push"
                    or run["head_repository"]["full_name"] != REPO or run["conclusion"] != "success"):
                continue
            jobs = github(f"actions/runs/{run['id']}/attempts/{run['run_attempt']}/jobs?per_page=100")
            if any(job["name"] == name and job["conclusion"] == "success"
                   and job["head_sha"] == sha for job in jobs["jobs"]):
                break
        else:
            raise InvalidRelease(f"waiting for exact-SHA {name}")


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


def wait_for(check):
    deadline = time.monotonic() + 900
    while True:
        try:
            return check()
        except InvalidRelease:
            if time.monotonic() >= deadline:
                raise
            time.sleep(15)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("manifest", "preflight", "authorization", "verify"))
    parser.add_argument("evidence", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--source-sha")
    args = parser.parse_args()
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
        wait_for(lambda: require_migration_checks(sha))
        GitHubAttestations().verify(evidence, "db-revalidation", source_sha=sha)
        require_current_dev(sha)
        args.output.write_bytes(raw)
        return
    if args.mode == "preflight":
        reviewer_policy()
        manifest = wait_for(lambda: verify_revalidation(raw, evidence))
        summary = f"Review DB01 rag_v21_teamdev, v2.2 only, dev {sha}, manifest SHA-256 {manifest.digest}"
        print(summary)
        with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as handle:
            print(summary, file=handle)
        return
    require_review(run)
    manifest = verify_revalidation(raw, evidence)
    require_migration_checks(sha)
    require_current_dev(sha)
    args.output.write_bytes(authorization_bytes(manifest, datetime.now(timezone.utc)))


if __name__ == "__main__":
    main()
