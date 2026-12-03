"""Classify the full diff before starting expensive database jobs."""

import os
from pathlib import Path
import subprocess
import sys


def database_input(path):
    if path.lower().endswith((".md", ".rst", ".adoc")):
        return False
    return path.startswith(("db/", "infra/database/", "apps/rag_pipeline/", "apps/pipeline/", "tests/integration/")) or path in {
        ".gitattributes", ".github/workflows/database-ci.yml", ".github/workflows/database-cd.yml",
        "requirements.txt", "infra/app/verify_database.py",
    }


if __name__ == "__main__":
    base, head = sys.argv[1:]
    if base == "0" * 40:
        base = subprocess.check_output(["git", "merge-base", "origin/dev", head], text=True).strip()
    paths = subprocess.check_output(["git", "diff", "--name-only", "--no-renames", "-z", base, head, "--"])
    relevant = any(database_input(path) for path in os.fsdecode(paths).split("\0"))
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as output:
        print(f"database={str(relevant).lower()}", file=output)
