"""Resolve the base of the exact tree tested by GitHub Actions."""

import json
import os
from pathlib import Path
import re
import subprocess


def require_sha(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{40}", value) or value == "0" * 40:
        raise ValueError("Missing or invalid CI commit SHA")
    return value


def comparison_base(base, head):
    """Call after resolving new-ref pushes. Never substitute the live base branch."""
    require_sha(base)
    require_sha(head)
    if os.environ.get("GITHUB_EVENT_NAME") != "pull_request":
        return base

    if os.environ.get("GITHUB_SHA") != head:
        raise ValueError("Expected the PR merge SHA from this run")
    pr = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))["pull_request"]
    expected = require_sha(pr["head"]["sha"])
    if pr["base"]["sha"] != base:
        raise ValueError("Unexpected PR event base")

    # The event base may predate the runner's synthetic merge. Its first
    # parent is the integrated target, its second must be THIS revision.
    row = subprocess.check_output(
        ["git", "--no-replace-objects", "rev-list", "--parents", "-n", "1", "HEAD"], text=True
    ).split()
    if len(row) != 3 or row[0] != head or row[2] != expected:
        raise ValueError("Expected the checked-out two-parent merge of this PR head")
    return require_sha(row[1])


def changed_paths(base, head):
    # Disable rename detection to include both old and new service paths.
    data = subprocess.check_output([
        "git", "diff", "--name-only", "--no-renames", "-z", require_sha(base), require_sha(head), "--"
    ])
    if data and not data.endswith(b"\0"):
        raise ValueError("Incomplete Git path list")
    return os.fsdecode(data).split("\0")[:-1]
