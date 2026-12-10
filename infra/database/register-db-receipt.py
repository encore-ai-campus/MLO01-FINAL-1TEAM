#!/usr/bin/env python3
"""Reconcile the installed DB01 release journal with a signed result."""

import argparse
import json
import os
from pathlib import Path
import runpy
import socket
import stat

from infra.release.contract import GitHubAttestations, InvalidRelease, read_manifest, read_receipt
from infra.release.journal import Journal
from migrate_v21 import HERE, psql, verify_identity


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("receipt", type=Path)
    args = parser.parse_args()
    if os.geteuid() != 0 or socket.gethostname().split(".", 1)[0] != "db01":
        raise SystemExit("Expected the DB01 root operator")

    pull = runpy.run_path(str(HERE / "pull-migrations.py"))
    root, database, container = pull["ROOT"], pull["DATABASE"], pull["CONTAINER"]
    verify_identity(container, database, pull["enroll_file"](root / "target.json"))
    verifier = GitHubAttestations()
    manifest = read_manifest(args.manifest.read_bytes(), verifier)
    receipt = read_receipt(args.receipt.read_bytes(), verifier)
    if receipt.service != "DB01" or len(manifest.targets) != 1:
        raise InvalidRelease("unexpected receipt target")
    if receipt.status == "DEPLOYED":
        if (root / "state/recovery-required").exists():
            raise InvalidRelease("recovery hold is active")
        entries = manifest.target("DB01").artifact.entries
        rows = json.loads(psql(container, database, """
            BEGIN READ ONLY;
            SELECT json_agg(json_build_array(version, filename, checksum, commit_sha, result) ORDER BY version)
              FROM db_release.migration_history;
            ROLLBACK;
        """))
        expected = [[version, Path(path).name, digest, manifest.source_sha, "success"]
                    for version, path, digest in entries]
        if rows is None or rows[-len(expected):] != expected:
            raise InvalidRelease("live migration history differs from the signed release")

    journal_path = root / "state/teamdev-release.sqlite3"
    info = journal_path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077:
        raise InvalidRelease("expected the existing private DB01 journal")
    journal = Journal(journal_path)
    journal.finish(manifest, receipt)
    print(f"DB01 release {manifest.sequence}: {journal.state(manifest, 'DB01')}")


if __name__ == "__main__":
    main()
