#!/usr/bin/env python3
"""Run one independently approved DB01 v2.3 increment using the existing journal."""

import argparse
from datetime import datetime, timezone
import fcntl
import os
from pathlib import Path
import runpy
import socket
import stat
import subprocess

from infra.release.contract import GitHubAttestations, InvalidRelease, read_manifest
from infra.release.journal import Journal
from infra.release.publish_teamdev_v22 import require_current_dev
from infra.release.v23_documents import verify_documents
from migrate_v21 import HERE


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source_sha")
    for name in ("manifest", "evidence", "approval", "v22_manifest", "v22_receipt"):
        parser.add_argument(name, type=Path)
    args = parser.parse_args()
    if os.geteuid() != 0 or socket.gethostname().split(".", 1)[0] != "db01":
        raise SystemExit("Expected the DB01 root operator")
    for prop, expected in (("UnitFileState", "disabled"), ("ActiveState", "inactive")):
        status = subprocess.check_output(
            ["systemctl", "show", "db-migrations.timer", "-p", prop, "--value"], text=True
        ).strip()
        if status != expected:
            raise InvalidRelease("expected the existing timer hold")
    os.umask(0o077)
    pull = runpy.run_path(str(HERE / "pull-migrations.py"))
    state = pull["ROOT"] / "state"
    journal_path = state / "teamdev-release.sqlite3"
    info = journal_path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077:
        raise InvalidRelease("expected the existing private DB01 journal")
    with (state / "v22-operator.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        require_current_dev(args.source_sha)
        raw, evidence, approval, old_manifest, old_receipt = (
            getattr(args, name).read_bytes()
            for name in ("manifest", "evidence", "approval", "v22_manifest", "v22_receipt")
        )
        manifest, authorization = verify_documents(
            raw, evidence, approval, old_manifest, old_receipt, args.source_sha,
            now=datetime.now(timezone.utc),
        )
        journal = Journal(journal_path)
        previous = read_manifest(old_manifest, GitHubAttestations())
        if journal.state(previous, "DB01") != "DEPLOYED":
            raise InvalidRelease("register the signed v2.2 receipt before entering maintenance")
        journal.add_manifest(manifest)
        journal.add_authorization(authorization)
        pull["reviewed_teamdev_v23_increment"](raw, evidence, journal, {}, datetime.now(timezone.utc))
        journal.verifying(manifest, "DB01")
        print("DB01 v2.3 verified; publish and register its signed result receipt.")


if __name__ == "__main__":
    main()
