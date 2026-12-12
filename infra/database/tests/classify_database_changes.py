"""Classify the full diff before starting expensive database jobs."""

import argparse
import os
from pathlib import Path
import re
import subprocess


ZERO_SHA = "0" * 40


def database_input(path):
    if path.lower().endswith((".md", ".rst", ".adoc")):
        return False
    return path.startswith(("db/", "infra/database/", "apps/rag_pipeline/", "apps/pipeline/", "tests/integration/")) or path in {
        ".gitattributes", ".github/workflows/database-ci.yml", ".github/workflows/database-cd.yml",
        ".github/workflows/release.yml", ".github/workflows/release-approval.yml",
        "infra/release/publish_teamdev_v22.py",
        ".github/scripts/classify_changes.py", ".github/scripts/test_classify_changes.py",
        "requirements.txt", "infra/app/verify_database.py",
    }


def changed_paths(base, head, *, new_ref=False):
    if not re.fullmatch(r"[0-9a-f]{40}", head) or head == ZERO_SHA:
        raise ValueError("Missing or invalid head commit")
    if new_ref and base == ZERO_SHA:
        command = ["git", "ls-tree", "-r", "--name-only", "-z", head, "--"]
    elif not new_ref and re.fullmatch(r"[0-9a-f]{40}", base) and base != ZERO_SHA:
        command = ["git", "diff", "--name-only", "--no-renames", "-z", base, head, "--"]
    else:
        raise ValueError("Missing or invalid base commit for database classification")
    return os.fsdecode(subprocess.check_output(command)).split("\0")[:-1]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("base")
    parser.add_argument("head")
    parser.add_argument("--new-ref", action="store_true")
    args = parser.parse_args()
    relevant = any(database_input(path) for path in changed_paths(args.base, args.head, new_ref=args.new_ref))
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        print(f"database={str(relevant).lower()}", file=output)


if __name__ == "__main__":
    main()
