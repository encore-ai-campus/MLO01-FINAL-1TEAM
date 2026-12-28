"""Classify the full diff before starting expensive database jobs."""

import argparse
import os
from pathlib import Path
import re
import subprocess


ZERO_SHA = "0" * 40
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
    if path.startswith(("apps/rag_api/auth/", "apps/rag_shared/auth_context.py",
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
        ".github/scripts/classify_changes.py", ".github/scripts/test_classify_changes.py",
        "requirements.txt", "infra/app/verify_database.py", ".env.example", "infra/app/.env.example",
    }


def classify(paths, *, allow_scoped=False):
    inputs = [p for p in paths if database_input(p)]
    if not inputs:
        return "none"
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
    if not re.fullmatch(r"[0-9a-f]{40}", head) or head == ZERO_SHA:
        raise ValueError("Missing or invalid head commit")
    if not re.fullmatch(r"[0-9a-f]{40}", base) or base == ZERO_SHA:
        raise ValueError("Missing or invalid base commit for database classification")
    command = ["git", "diff", "--name-only", "--no-renames", "-z", base, head, "--"]
    return os.fsdecode(subprocess.check_output(command)).split("\0")[:-1]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("base")
    parser.add_argument("head")
    parser.add_argument("--new-ref", action="store_true")
    args = parser.parse_args()
    base = comparison_base(args.base, args.head, new_ref=args.new_ref)
    paths = changed_paths(base, args.head)
    event = os.environ.get("GITHUB_EVENT_NAME")
    scoped = event == "pull_request" or (
        event == "push" and os.environ.get("GITHUB_REF", "").startswith("refs/heads/infra/")
    )
    suite = classify(paths, allow_scoped=scoped)
    print(f"Database CI: {suite} ({len(paths)} paths, {base}..{args.head})")
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        print(f"database={str(suite != 'none').lower()}", file=output)
        print(f"suite={suite}", file=output)
        print(f"base={base}", file=output)


if __name__ == "__main__":
    main()
