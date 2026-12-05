"""Check that versioned SQL only grows at the end of the migration history."""

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from migrate_v21 import git_plan, pending
from release_policy import verify_release


if __name__ == "__main__":
    before, head = sys.argv[1:]
    previous = git_plan(Path.cwd(), before)
    candidate = git_plan(Path.cwd(), head)
    changes = pending(candidate, {version: list(item[:2]) for version, item in previous.items()})
    print(f"{len(changes)} append-only migration(s)")
    verify_release(changes)
    for version in candidate:
        contract = Path(f"infra/database/tests/contracts/{version}.sh")
        if not contract.is_file() or contract.is_symlink():
            raise ValueError(f"Missing receipt/publication integration test: {contract}")
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as output:
        print(f"has_migrations={str(bool(changes)).lower()}", file=output)
