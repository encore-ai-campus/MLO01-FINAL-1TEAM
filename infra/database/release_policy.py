"""Eligibility checks shared by isolated CI and the installed DB01 service."""

import argparse
from pathlib import Path

from migrate_v21 import git_plan, pending


# Known incompatible candidates. Reopening them requires reviewing this policy
# with the fixed worker/backend contract and reinstalling the reviewed DB01 code.
HELD_VERSIONS = frozenset({"20261202_01", "20261203_01"})


def verify_release(changes):
    for version, (name, _, _) in changes.items():
        if version in HELD_VERSIONS or "rag_v23" in name:
            raise ValueError(f"Release held: {name}; receipt, publication and definer contract unresolved")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("base")
    parser.add_argument("head")
    options = parser.parse_args()
    before = git_plan(Path.cwd(), options.base)
    candidate = git_plan(Path.cwd(), options.head)
    verify_release(pending(candidate, {version: list(item[:2]) for version, item in before.items()}))


if __name__ == "__main__":
    main()
