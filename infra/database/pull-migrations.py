#!/usr/bin/env python3
"""Poll trusted GitHub-hosted release checks from an administrator-installed service."""

import json
import os
from pathlib import Path
import re
import stat
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from migrate_v21 import HISTORY, MIGRATIONS, VERIFY, apply, git_plan, pending, psql, run
from release_policy import verify_release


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
    if (ROOT / "state" / "recovery-required").exists():
        raise RuntimeError("Recovery hold is active")
    history = json.loads(psql(CONTAINER, DATABASE, "BEGIN READ ONLY;\n" + VERIFY + HISTORY + "COMMIT;\n"))
    last_success = None
    if history:
        last_success = psql(CONTAINER, DATABASE,
                            "BEGIN READ ONLY; SELECT max(applied_at) FROM db_release.migration_history; COMMIT;")
    changes = pending(plan, history)
    status("migration_inventory", baseline="v2.1", applied_versions=list(history), pending_versions=list(changes),
           last_success=last_success, dev_commit=dev_sha)
    if not changes:
        return
    verify_release(changes)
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
    hooks = ROOT / "bin" / "service-checks"
    if not hooks.is_file() or hooks.is_symlink() or hooks.stat().st_uid != 0 or hooks.stat().st_mode & 0o022:
        raise RuntimeError("Reviewed DB01 service checks for APP01 and PIPE01 must be provisioned")
    status("migration_start", commit=sha, ci_run=ci_run, cd_run=cd_run)
    apply(CONTAINER, DATABASE, ROOT / "state", plan, sha, service_checks=hooks)
    status("migration_success", commit=sha)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        status("migration_failed", error_type=type(exc).__name__,
               recovery_required=(ROOT / "state" / "recovery-required").exists())
        raise
