"""Classify the complete Git diff for APP, RAG and Database workflows."""

import argparse
import os
from pathlib import Path
import re
import subprocess


SCOPES = ("app_ci", "rag_ci", "app_image")
DB_CI_INPUTS = {
    ".github/workflows/database-ci.yml",
    ".github/scripts/classify_changes.py",
    ".github/scripts/test_classify_changes.py",
    "infra/app/verify_database.py",
}
APP_INPUTS = {
    ".dockerignore",
    "requirements.txt",
    "infra/app/Dockerfile",
    "infra/app/Dockerfile.dockerignore",
}
DB_FIXTURES = {
    "db/init.sql",
    "db/legacy/init-v1.12.sql",
    "infra/database/compose.yml",
    "infra/database/schema-v2.1-roles.sql",
    "infra/database/v2.2/login.sql",
}


def classify(paths):
    selected = set()
    for path in paths:
        if path.lower().endswith((".md", ".rst", ".adoc")):
            continue
        if path in APP_INPUTS or path.startswith(("apps/rag_api/", "apps/rag_shared/", "apps/ui/")):
            selected.update(SCOPES)
        if path in DB_FIXTURES:
            selected.update(("app_ci", "rag_ci"))
        if path.startswith(("infra/app/", ".github/scripts/")) or path == ".github/workflows/app-ci.yml":
            selected.add("app_ci")
        if path.startswith(("tests/", "scripts/", "apps/pipeline/", "apps/rag_pipeline/", ".github/scripts/")) or path in {
            "pytest.ini", ".github/workflows/rag-ci.yml",
        }:
            selected.add("rag_ci")
    return selected


def database_changed(paths):
    return any(path in DB_CI_INPUTS or path.startswith(("db/", "infra/database/")) for path in paths)


def changed_paths(base, head):
    for commit in (base, head):
        if not re.fullmatch(r"[0-9a-f]{40}", commit) or commit == "0" * 40:
            raise ValueError("Cannot classify changes without both Git commits")
    # Include both sides of a rename, so moving a runtime file outside its
    # previous path still validates the service that lost it.
    paths = subprocess.check_output(["git", "diff", "--name-only", "--no-renames", "-z", base, head, "--"])
    return os.fsdecode(paths).split("\0")[:-1]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("base")
    parser.add_argument("head")
    parser.add_argument("--database", action="store_true")
    parser.add_argument("--new-ref", action="store_true")
    args = parser.parse_args()
    if args.new_ref:
        if not args.database or args.base != "0" * 40 or not re.fullmatch(r"[0-9a-f]{40}", args.head):
            parser.error("New-ref classification requires a zero base and a Git commit")
        tree = subprocess.check_output(["git", "ls-tree", "-r", "--name-only", "-z", args.head, "--"])
        paths = os.fsdecode(tree).split("\0")[:-1]
    else:
        paths = changed_paths(args.base, args.head)
    if args.database:
        results = [f"database_ci={'true' if database_changed(paths) else 'false'}"]
    else:
        selected = classify(paths)
        results = [f"{scope}={'true' if scope in selected else 'false'}" for scope in SCOPES]
    print(f"Classified {len(paths)} changed path(s): {', '.join(results)}")
    if output := os.environ.get("GITHUB_OUTPUT"):
        with Path(output).open("a", encoding="utf-8") as stream:
            stream.write("\n".join(results) + "\n")


if __name__ == "__main__":
    main()
