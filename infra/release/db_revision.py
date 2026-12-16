"""Bind DB01 release evidence to the protected dev first-parent history."""

import re
import subprocess

from .contract import InvalidRelease, REPO

# Explicit paths only. New workflows, unknown inputs and mixed commits require
# fresh evidence. Never classify a path under migrations by its extension.
INDEPENDENT = frozenset({
    "README.md",
    ".github/scripts/discord_channels.py",
    ".github/scripts/discord_deployment.py",
    ".github/tests/test_discord_channels.py",
    ".github/tests/test_discord_comment.py",
    ".github/tests/test_discord_main_approval.py",
    ".github/tests/test_discord_pr_events.py",
    ".github/tests/test_discord_deployment.py",
    ".github/workflows/deployment-notification-ci.yml",
    ".github/workflows/discord-comment-notify.yml",
    ".github/workflows/discord-deployment.yml",
    ".github/workflows/discord-main-approval.yml",
    ".github/workflows/discord-notification-ci.yml",
    ".github/workflows/discord-notify.yml",
})


def _git(repository, *args):
    try:
        return subprocess.check_output(
            ["git", "--no-replace-objects", "-C", str(repository), *args],
            timeout=30, stderr=subprocess.PIPE,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise InvalidRelease("cannot verify protected dev history") from exc


def _independent(repository, parent, commit):
    # Check both sides of renames. Inspect file modes to reject symlinks,
    # submodules and type changes even under otherwise allowed paths.
    raw = _git(repository, "diff-tree", "--no-commit-id", "--no-renames",
               "--ignore-submodules=none", "--raw", "-r", "-z", parent, commit, "--")
    fields = raw.split(b"\0")
    if fields.pop() or len(fields) % 2:
        raise InvalidRelease("incomplete dev diff")
    for header, name in zip(fields[::2], fields[1::2]):
        old, new, *_ = header.removeprefix(b":").split()
        if {old, new} - {b"000000", b"100644", b"100755"}:
            return False
        path = name.decode("utf-8", "surrogateescape")
        if path not in INDEPENDENT and not (path.startswith(("doc/", "docs/")) and path.endswith(".md")):
            return False
    return True


def _validate_sha(sha):
    if not isinstance(sha, str) or not re.fullmatch("[0-9a-f]{40}", sha):
        raise InvalidRelease("invalid DB revision")


def _evidence_chain(repository, tip):
    """Newest first, through the last substantive change, including that base."""
    _validate_sha(tip)
    commits = _git(repository, "rev-list", "--first-parent", "--max-count=257", tip, "--").decode().splitlines()
    if not commits or commits[0] != tip:
        raise InvalidRelease("missing dev history")
    index = 0
    for child, parent in zip(commits, commits[1:]):
        if not _independent(repository, parent, child):
            break
        index += 1
    else:
        if len(commits) == 257 or _git(repository, "rev-parse", "--is-shallow-repository").strip() != b"false":
            raise InvalidRelease("incomplete DB release history")
    return commits[:index + 1]


def requires_rehearsal(repository, before, tip):
    # Compare every first-parent edge, not just the net diff of a multi-commit push.
    _validate_sha(before)
    return before not in _evidence_chain(repository, tip)


def evidence_base(repository, tip, *required, select_push=None):
    """Validate signed revisions, then optionally resolve the actual rehearsal push."""
    commits = _evidence_chain(repository, tip)
    previous = len(commits) - 1
    for sha in required:
        _validate_sha(sha)
        if sha not in commits[:previous + 1]:
            raise InvalidRelease("DB inputs changed or revision is outside protected dev history")
        previous = commits.index(sha)
    if select_push is None or not required or commits[-1] == required[0]:
        return commits[-1]
    # A rebase can put the last DB edit and later independent commits in one
    # push. Never use an older DB state or a push after the signed manifest.
    candidates = commits[commits.index(required[0]):]
    return select_push(tuple(reversed(candidates)))


def _include_tip(repository, tip):
    """An Actions checkout may predate a merge during Environment review."""
    if not isinstance(tip, str) or not re.fullmatch("[0-9a-f]{40}", tip):
        raise InvalidRelease("invalid protected dev tip")
    try:
        _git(repository, "cat-file", "-e", tip + "^{commit}")
    except InvalidRelease:
        _git(repository, "fetch", "--no-tags", "--no-write-fetch-head",
             f"https://github.com/{REPO}.git", "refs/heads/dev")
        _git(repository, "cat-file", "-e", tip + "^{commit}")


def protected_history(repository, branch, *required, select_push=None):
    if branch["protected"] is not True:
        raise InvalidRelease("expected a protected dev branch")
    tip = branch["commit"]["sha"]
    _include_tip(repository, tip)
    return tip, evidence_base(repository, tip, *required, select_push=select_push)


if __name__ == "__main__":
    import sys

    before, tip = sys.argv[1:]
    print("rehearsal=" + str(requires_rehearsal(".", before, tip)).lower())
