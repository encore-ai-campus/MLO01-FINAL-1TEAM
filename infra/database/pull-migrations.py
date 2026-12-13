#!/usr/bin/env python3
"""Poll trusted GitHub-hosted release checks from an administrator-installed service."""

import json
import os
from pathlib import Path
import re
import stat
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from migrate_v21 import HISTORY, MIGRATIONS, VERIFY, apply, git_plan, pending, psql, run, verify_identity
from release_policy import (
    REVIEWED_SHA, ReviewedTeamdevV22Release, ReviewedTeamdevV23Increment, verify_release,
)
from deployment_status import safe_publish


REPO = "encore-ai-campus/MLO01-FINAL-1TEAM"
ROOT = Path("/opt/database/db-cd")
DATABASE = "rag_v21_teamdev"
CONTAINER = "rag-postgres"
CI_CHECK = "Verify versioned DB migrations"
GITHUB_ACTIONS = 15368


def github(path, **query):
    url = f"https://api.github.com/repos/{REPO}/{path}?{urlencode(query)}"
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "teamdev-db-cd"}
    with urlopen(Request(url, headers=headers), timeout=20) as response:
        return json.load(response)


def successful_run(sha, workflow, check):
    runs = github(f"actions/workflows/{workflow}/runs", branch="dev", event="push",
                  head_sha=sha, per_page=10)["workflow_runs"]
    for item in runs:
        if (item["head_sha"] != sha or item["event"] != "push" or item["head_branch"] != "dev" or
                item["conclusion"] != "success" or item["status"] != "completed" or
                item["path"] != f".github/workflows/{workflow}" or
                item["head_repository"]["full_name"] != REPO or
                item["repository"]["full_name"] != REPO):
            continue
        jobs = github(f"actions/runs/{item['id']}/attempts/{item['run_attempt']}/jobs")["jobs"]
        if any(job["name"] == check and
               job["conclusion"] == "success" and job["head_sha"] == sha for job in jobs):
            return item["id"]
    return None


def protected_dev():
    branch_rules = github("rules/branches/dev")
    for ruleset_id in {rule["ruleset_id"] for rule in branch_rules if rule["ruleset_source_type"] == "Repository"}:
        ruleset = github(f"rulesets/{ruleset_id}")
        # The public API can omit bypass_actors. Independently verify the
        # merged PR and its approval before accepting the revision either way.
        if ruleset.get("enforcement") != "active" or ruleset.get("bypass_actors", []):
            continue
        rules = {rule["type"]: rule.get("parameters", {}) for rule in ruleset["rules"]}
        reviews = rules.get("pull_request", {})
        checks = rules.get("required_status_checks", {})
        if (reviews.get("required_approving_review_count", 0) >= 1 and reviews.get("dismiss_stale_reviews_on_push")
                and "non_fast_forward" in rules and "deletion" in rules
                and checks.get("strict_required_status_checks_policy")
                and {"context": CI_CHECK, "integration_id": GITHUB_ACTIONS} in checks.get("required_status_checks", [])):
            return True
    return False


def approved_merge(sha):
    for item in github(f"commits/{sha}/pulls", per_page=100):
        if item["base"]["ref"] != "dev" or item["base"]["repo"]["full_name"] != REPO:
            continue
        pull = github(f"pulls/{item['number']}")
        if not pull["merged"] or pull["merge_commit_sha"] != sha:
            continue
        latest = {}
        for review in github(f"pulls/{item['number']}/reviews", per_page=100):
            if review["user"] and review["state"] in {"APPROVED", "CHANGES_REQUESTED", "DISMISSED"}:
                latest[review["user"]["id"]] = review
        if any(reviewer != pull["user"]["id"] and review["state"] == "APPROVED"
               and review["commit_id"] == pull["head"]["sha"]
               and review["author_association"] in {"OWNER", "MEMBER", "COLLABORATOR"}
               for reviewer, review in latest.items()):
            return True
    return False


def status(event, **fields):
    print(json.dumps({"event": event, "database": DATABASE, **fields}, sort_keys=True), flush=True)
    safe_publish(ROOT, event, fields)


def enroll_file(path):
    info = path.lstat()
    if info.st_uid != 0 or not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
        raise RuntimeError("Expected private root-owned database identity enrollment")
    value = json.loads(path.read_text())
    if (set(value) != {"database", "oid", "system_identifier"} or value["database"] != DATABASE
            or type(value["oid"]) is not int or value["oid"] < 1
            or not re.fullmatch(r"[0-9]{1,20}", value["system_identifier"])):
        raise RuntimeError("Invalid database identity enrollment")
    return value


def fetch_dev(repository):
    git = ["git", "-C", str(repository)]
    trusted_ref = "refs/remotes/origin/dev"
    refs = run(git + ["for-each-ref", "--format=%(objectname)", trusted_ref]).decode().splitlines()
    previous = refs[0] if refs else "0" * 40
    run(git + ["fetch", "--no-tags", f"https://github.com/{REPO}.git", "refs/heads/dev"])
    candidate = run(git + ["rev-parse", "FETCH_HEAD^{commit}"]).decode().strip()
    if refs:
        run(git + ["merge-base", "--is-ancestor", previous, candidate])
    run(git + ["update-ref", trusted_ref, candidate, previous])
    return candidate


def inventory(plan, dev_sha):
    history = json.loads(psql(CONTAINER, DATABASE, "BEGIN READ ONLY;\n" + VERIFY + HISTORY + "COMMIT;\n"))
    last_success = None
    if history:
        last_success = psql(CONTAINER, DATABASE,
                            "BEGIN READ ONLY; SELECT max(applied_at) FROM db_release.migration_history; COMMIT;")
    changes = pending(plan, history)
    status("migration_inventory", baseline="v2.1", applied_versions=list(history), pending_versions=list(changes),
           last_success=last_success, dev_commit=dev_sha)
    return changes


def enabled_identity():
    enabled = ROOT / "enabled"
    if not enabled.exists():
        print("Team development DB automation is disabled")
        return
    info = enabled.lstat()
    if os.geteuid() != 0 or info.st_uid != 0 or not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
        raise SystemExit("Expected a private administrator-owned enable file")
    if enabled.read_text() != "rag_v21_teamdev\n":
        raise SystemExit("Invalid development target in enable file")
    return enroll_file(ROOT / "target.json")


def reviewed_teamdev_v22_release(manifest, evidence, journal, receipts, observed_at):
    """Accept only a separately approved v2.2 manifest from the trusted feed."""
    release = ReviewedTeamdevV22Release(manifest, evidence, journal, receipts, observed_at)
    apply_reviewed_release(release)


def reviewed_teamdev_v23_increment(manifest, evidence, journal, receipts, observed_at):
    """Continue the approved v2.2 chain with a separate v2.3-only manifest."""
    release = ReviewedTeamdevV23Increment(manifest, evidence, journal, receipts, observed_at)
    apply_reviewed_release(release)


def apply_reviewed_release(release):
    identity = enabled_identity()
    if identity is None:
        raise RuntimeError("Team development DB automation is disabled")
    repository = ROOT / "repo.git"
    sha = fetch_dev(repository)
    if sha != release.manifest.source_sha or not protected_dev():
        raise RuntimeError("Expected the current protected dev release")
    if not approved_merge(REVIEWED_SHA) or not approved_merge(sha):
        raise RuntimeError("Expected independently reviewed migration and revalidation merges")
    ci = successful_run(sha, "database-ci.yml", CI_CHECK)
    revalidation = successful_run(sha, "database-cd.yml", "Revalidate the previously merged v2.2 and v2.3 batch")
    if not ci or not revalidation:
        raise RuntimeError("Expected successful exact-SHA Database CI and revalidation")
    hooks = reviewed_hooks()
    plan = release.select_plan(git_plan(repository, sha))
    apply(CONTAINER, DATABASE, ROOT / "state", plan, sha,
          service_checks=hooks, identity=identity, reviewed_release=release)


def reviewed_hooks():
    hooks = ROOT / "bin" / "service-checks"
    if not hooks.is_file() or hooks.is_symlink() or hooks.stat().st_uid != 0 or hooks.stat().st_mode & 0o022:
        raise RuntimeError("Reviewed DB01 service checks for APP01 and PIPE01 must be provisioned")
    return hooks


def main():
    identity = enabled_identity()
    if identity is None:
        return
    verify_identity(CONTAINER, DATABASE, identity)
    repository = ROOT / "repo.git"
    git = ["git", "-C", str(repository)]
    dev_sha = fetch_dev(repository)
    plan = git_plan(repository, dev_sha)
    if (ROOT / "state" / "recovery-required").exists():
        raise RuntimeError("Recovery hold is active")
    changes = inventory(plan, dev_sha)
    if not changes:
        return
    if run(git + ["ls-tree", "--name-only", dev_sha, "--", "infra/database/releases"]):
        status("migration_blocked", reason="DB01 release requires the signed manual execution path", commit=dev_sha)
        return
    try:
        verify_release(changes)
    except ValueError as error:
        status("migration_blocked", reason=str(error), commit=dev_sha)
        return
    if not protected_dev():
        raise RuntimeError("The required dev ruleset could not be verified")
    sha = run(git + ["log", "-1", "--first-parent", "--format=%H", dev_sha, "--", MIGRATIONS]).decode().strip()
    if not re.fullmatch(r"[0-9a-f]{40}", sha) or git_plan(repository, sha) != plan:
        raise RuntimeError("Current dev plan does not match its last migration commit")
    if not approved_merge(sha):
        raise RuntimeError("The migration commit does not match an independently approved dev PR")
    ci_run = successful_run(sha, "database-ci.yml", CI_CHECK)
    cd_run = successful_run(sha, "database-cd.yml", "Verify development migration release")
    if not ci_run or not cd_run:
        status("migration_blocked", reason="missing successful Database CI and CD for this SHA", commit=sha)
        return
    hooks = reviewed_hooks()
    status("migration_start", commit=sha, ci_run=ci_run, cd_run=cd_run)
    apply(CONTAINER, DATABASE, ROOT / "state", plan, sha, service_checks=hooks, identity=identity)
    inventory(plan, dev_sha)
    status("migration_success", commit=sha)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        recovery = (ROOT / "state" / "recovery-required").exists()
        status("recovery_required" if recovery else "migration_failed", error_type=type(exc).__name__,
               recovery_required=recovery)
        raise
