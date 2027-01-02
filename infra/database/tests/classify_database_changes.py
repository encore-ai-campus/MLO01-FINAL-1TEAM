"""Classify the full diff before starting expensive database jobs."""

import argparse
import os
from pathlib import Path
import re
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / ".github/scripts"))
import ci_diff
from classify_changes import REGISTRATION_INPUTS


ZERO_SHA = "0" * 40
ADMIN_DIR = "infra/rehearsal/first_admin/"
ADMIN_FILES = ("candidate.py", "exercise.py", "lifecycle.py", "exercise_lifecycle.py",
               "exercise_demo.py", "personnel.py", "exercise_personnel.py", "exercise_reviewed.py",
               "exercise_end_date.py")
LOCAL_SQL = "infra/database/migrations/v2.1/20261223_04_local_auth.sql"
ADMIN_IMPORTS = {"apps/rag_shared/audit.py", "apps/rag_shared/errors.py", "apps/rag_shared/sql.py"}


def first_admin_scope(paths, root=Path(".")):
    """Run in the migration job, never against an external service or the APP image job."""
    changed = any(p.startswith(ADMIN_DIR) and p.endswith(".py") for p in paths)
    lab = root / ADMIN_DIR
    if not lab.exists() and not changed:
        return "absent"
    if not any(database_input(p) or p in ADMIN_IMPORTS or p.startswith("apps/rag_api/audit/")
               or p.startswith(ADMIN_DIR) and p.endswith(".py") for p in paths):
        return "unrelated"
    for name in ADMIN_FILES:
        file = lab / name
        if lab.is_symlink() or file.is_symlink() or not file.is_file() or not file.stat().st_size:
            raise ValueError(f"Incomplete first administrator exercise: {name}")
    if any(file.name not in ADMIN_FILES for file in lab.glob("exercise_*.py")):
        raise ValueError("Register new first administrator scenarios in the isolated runner")
    migration = root / LOCAL_SQL
    if not migration.exists() and LOCAL_SQL not in paths:
        return "waiting-for-local"
    if migration.is_symlink() or not migration.is_file() or not migration.stat().st_size:
        raise ValueError("Missing LOCAL migration for first administrator exercise")
    return "required"


# Only these inputs are independent of BOTH the v1.12 shadow restore and
# the three frozen v2.1 worktrees. Unrecognized DB inputs get the full suite.
VERSIONED_PREFIXES = (
    "infra/database/migrations/v2.1/",
    "infra/database/tests/contracts/",
    "apps/rag_pipeline/", "apps/pipeline/", "tests/integration/",
)
VERSIONED_FILES = {
    "infra/database/migration-verify.sql",
    "infra/database/v23-cutover-readiness.sql",
    "infra/database/tests/rehearse-versioned.sh",
    "infra/database/tests/verify_deployment_safety.py",
    "infra/rehearsal/fixtures/prepare-rag-v22-owners.sql",
}


def database_input(path):
    # A non-SQL addition (even README.md) in the executable plan must reach git_plan.
    if path.startswith("infra/database/migrations/v2.1/"):
        return True
    if path.lower().endswith((".md", ".rst", ".adoc")):
        return False
    if path in {"apps/ui/main.py", "apps/rag_shared/db_contract_v24.py", "apps/rag_shared/image_db.py"}:
        return True
    if path.startswith((*REGISTRATION_INPUTS, "apps/rag_api/auth/", "apps/rag_shared/auth_context.py",
                        "infra/reverse-proxy/web01-local-auth", "infra/reverse-proxy/web02-local-auth",
                        "infra/reverse-proxy/app01-web02-local-auth",
                        "apps/ui/static/login/", "apps/ui/templates/",
                        "apps/ui/static/js/ui.js", "apps/ui/api_client.py", "apps/rag_api/adapters/rest/public.py",
                        "apps/rag_api/adapters/rest/deps.py")):
        return True
    return path.startswith(("db/", "infra/database/", "infra/release/", "infra/rehearsal/fixtures/",
                            "apps/rag_pipeline/", "apps/pipeline/", "tests/integration/")) or path in {
        ".gitattributes", ".github/workflows/database-ci.yml", ".github/workflows/database-cd.yml",
        ".github/workflows/release.yml", ".github/workflows/release-approval.yml",
        ".github/workflows/release-contract-ci.yml", ".github/workflows/release-receipts.yml",
        ".github/scripts/ci_diff.py", ".github/scripts/test_ci_diff.py",
        ".github/scripts/classify_changes.py", ".github/scripts/test_classify_changes.py",
        "requirements.txt", "infra/app/verify_database.py", ".env.example", "infra/app/.env.example",
    }


# Neither the legacy shadow restore nor the pinned v2.1 worktrees load these
# current service files. Still run versioned migrations, including LOCAL.
CURRENT_AUTH = (
    *REGISTRATION_INPUTS,
    "apps/rag_api/auth/", "apps/rag_shared/auth_context.py", "apps/ui/main.py",
    "apps/ui/templates/", "apps/ui/static/login/", "apps/ui/static/js/ui.js",
    "apps/ui/api_client.py", "apps/rag_api/adapters/rest/public.py",
    "apps/rag_api/adapters/rest/deps.py", "infra/reverse-proxy/web01-local-auth",
    "infra/reverse-proxy/web02-local-auth", "infra/reverse-proxy/app01-web02-local-auth",
)


def classify(paths, *, allow_scoped=False, first_admin=False, current_pr=False):
    inputs = [p for p in paths if database_input(p)]
    if not inputs and not first_admin:
        return "none"
    if allow_scoped and current_pr and inputs and all(
        p == "apps/rag_pipeline/auth.py" or p.startswith(CURRENT_AUTH + ("tests/integration/",))
        for p in inputs
    ):
        return "versioned"
    if allow_scoped and all(p in VERSIONED_FILES or p.startswith(VERSIONED_PREFIXES) for p in inputs):
        return "versioned"
    return "full"


def comparison_base(base, head, *, new_ref=False):
    if new_ref:
        if base != ZERO_SHA or not re.fullmatch(r"[0-9a-f]{40}", head) or head == ZERO_SHA:
            raise ValueError("Expected an initial push with a valid head")
        return subprocess.check_output(["git", "merge-base", "origin/dev", head], text=True).strip()
    return base


def changed_paths(base, head, *, new_ref=False):
    base = comparison_base(base, head, new_ref=new_ref)
    return ci_diff.changed_paths(base, head)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("base")
    parser.add_argument("head")
    parser.add_argument("--new-ref", action="store_true")
    args = parser.parse_args()
    base = comparison_base(args.base, args.head, new_ref=args.new_ref)
    base = ci_diff.comparison_base(base, args.head)
    paths = changed_paths(base, args.head)
    event = os.environ.get("GITHUB_EVENT_NAME")
    scoped = event == "pull_request" or (
        event == "push" and os.environ.get("GITHUB_REF", "").startswith("refs/heads/infra/")
    )
    admin = None
    if os.environ.get("CHECK_FIRST_ADMIN") == "1":
        admin = first_admin_scope(paths)
        print(f"First administrator isolation: {admin}")
        if admin == "waiting-for-local":
            print("::notice::First administrator scenarios NOT RUN. LOCAL migration is not present.")
        if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
            with Path(summary).open("a", encoding="utf-8") as stream:
                print(f"First administrator DB exercise selection: {admin}", file=stream)
    suite = classify(paths, allow_scoped=scoped, first_admin=admin == "required",
                     current_pr=event == "pull_request")
    print(f"Database CI: {suite} ({len(paths)} paths, {base}..{args.head})")
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        print(f"database={str(suite != 'none').lower()}", file=output)
        print(f"suite={suite}", file=output)
        print(f"base={base}", file=output)
        if admin is not None:
            print(f"first_admin={admin}", file=output)


if __name__ == "__main__":
    main()
