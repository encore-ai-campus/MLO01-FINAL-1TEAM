"""Inventory a previously merged DB01 batch for isolated CI revalidation."""

import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from migrate_v21 import MIGRATIONS, git_plan, pending, run


def evidence(repository, candidate, request):
    baseline = request["baseline_sha"]
    reviewed = request["migration_sha"]
    baseline_plan = git_plan(repository, baseline)
    reviewed_plan = git_plan(repository, reviewed)
    candidate_plan = git_plan(repository, candidate)

    git = ["git", "-C", str(repository)]
    run(git + ["merge-base", "--is-ancestor", baseline, reviewed])
    run(git + ["merge-base", "--is-ancestor", reviewed, candidate])

    history = {version: list(entry[:2]) for version, entry in baseline_plan.items()}
    batch = pending(reviewed_plan, history)
    actual = [{"version": version, "sha256": digest} for version, (_, digest, _) in batch.items()]
    if not actual or actual != request["migrations"]:
        raise ValueError("Revalidation request does not match the reviewed migration batch")

    reviewed_history = {version: list(entry[:2]) for version, entry in reviewed_plan.items()}
    pending(candidate_plan, reviewed_history)

    return {
        "schema_version": 1,
        "target": "rag_v21_teamdev",
        "source_sha": candidate,
        "migration_sha": reviewed,
        "baseline_sha": baseline,
        "migrations": [
            {"version": version, "path": f"{MIGRATIONS}/{name}", "sha256": digest}
            for version, (name, digest, _) in batch.items()
        ],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("head")
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    repository = Path.cwd()
    request = json.loads((repository / "infra/database/revalidation/teamdev-v23.json").read_text(encoding="utf-8"))
    payload = evidence(repository, args.head, request)
    args.output.write_text(json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
