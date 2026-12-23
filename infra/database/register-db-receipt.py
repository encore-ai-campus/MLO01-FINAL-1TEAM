#!/usr/bin/env python3
"""Reconcile the installed DB01 release journal with a signed result."""

import argparse
import os
from pathlib import Path
import runpy
import socket
import stat
import sys

from infra.release.contract import GitHubAttestations, InvalidRelease, read_manifest, read_receipt
from infra.release.db01 import db_target
from infra.release.journal import Journal
from db_receipt import observed_receipt, verify_applied
from migrate_v21 import HERE, verify_identity


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("receipt", type=Path, nargs="?")
    parser.add_argument("--observe", action="store_true", help="export the live verification result for independent signing")
    args = parser.parse_args()
    if args.observe == (args.receipt is not None):
        parser.error("provide a signed receipt to register, or use --observe to export a result")
    if os.geteuid() != 0 or socket.gethostname().split(".", 1)[0] != "db01":
        raise SystemExit("Expected the DB01 root operator")

    pull = runpy.run_path(str(HERE / "pull-migrations.py"))
    root, database, container = pull["ROOT"], pull["DATABASE"], pull["CONTAINER"]
    verify_identity(container, database, pull["enroll_file"](root / "target.json"))
    verifier = GitHubAttestations()
    manifest = read_manifest(args.manifest.read_bytes(), verifier)
    journal_path = root / "state/teamdev-release.sqlite3"
    info = journal_path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077:
        raise InvalidRelease("expected the existing private DB01 journal")
    journal = Journal(journal_path)
    if args.observe:
        sys.stdout.buffer.write(observed_receipt(container, database, manifest, journal, journal_path.parent))
        return
    receipt = read_receipt(args.receipt.read_bytes(), verifier)
    register_verified_receipt(container, database, manifest, receipt, journal, journal_path.parent)
    print(f"DB01 release {manifest.sequence}: {journal.state(manifest, 'DB01')}")


def register_verified_receipt(container, database, manifest, receipt, journal, state):
    if receipt.service != "DB01" or len(manifest.targets) != 1:
        raise InvalidRelease("unexpected receipt target")
    if receipt.status == "DEPLOYED":
        if (state / "recovery-required").exists():
            raise InvalidRelease("recovery hold is active")
        # Signed batches are ordered and contiguous. Recheck the live catalog
        # after independent signing, including successors of the APP grants.
        # Earlier receipts retain their history-only reconciliation.
        last = db_target(manifest).artifact.entries[-1][0]
        verify_applied(container, database, manifest, verify_catalog=last >= "20261209_02")
    journal.finish(manifest, receipt)


if __name__ == "__main__":
    main()
