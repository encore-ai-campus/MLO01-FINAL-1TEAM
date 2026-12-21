#!/usr/bin/env python3
"""Run the approved successor of the enrolled DB01 release."""

import argparse
import fcntl
import json
from pathlib import Path
import runpy
import stat
from functools import partial

from infra.release.contract import GitHubAttestations, InvalidRelease, read_authorization, read_manifest, require_eligible
from infra.release.db01 import SERVICE, ReviewedDB01Release, deployed_predecessor, now, require_checks
from infra.release.journal import Journal
from db_maintenance import WriteFence, private_path, require_db01, require_timer_hold
from db_receipt import verify_applied
from migrate_v21 import HERE, HISTORY, apply, psql, run, verify_identity


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("manifest", "authorization", "predecessor_manifest", "predecessor_receipt"):
        parser.add_argument(name, type=Path)
    parser.add_argument("--authorization-sha", help="Exact protected dev SHA of the approval run if different")
    args = parser.parse_args()
    require_db01()
    require_timer_hold()

    pull = runpy.run_path(str(HERE / "pull-migrations.py"))
    root, container, database = (pull[name] for name in ("ROOT", "CONTAINER", "DATABASE"))
    state = private_path(root / "state", stat.S_ISDIR)
    journal_path = private_path(state / "teamdev-release.sqlite3", stat.S_ISREG)
    verifier = GitHubAttestations()
    with (state / "v22-operator.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        identity = pull["enabled_identity"]()
        if identity is None or (state / "recovery-required").exists():
            raise InvalidRelease("the team database is disabled or has an unresolved recovery hold")
        verify_identity(container, database, identity)
        raw = args.manifest.read_bytes()
        manifest = read_manifest(raw, verifier)
        predecessor = deployed_predecessor(args.predecessor_manifest.read_bytes(), args.predecessor_receipt.read_bytes(), verifier)
        sha = manifest.source_sha
        signer = sha if args.authorization_sha is None else args.authorization_sha
        repository = root / "repo.git"
        pull["fetch_dev"](repository)
        if not pull["protected_dev"]():
            raise InvalidRelease("expected protected dev rules")
        tip = require_checks(sha, repository=repository, signer=signer)
        for revision in dict.fromkeys((sha, signer, tip)):
            if not pull["approved_merge"](revision):
                raise InvalidRelease("expected independently reviewed protected dev merges")
        approval = read_authorization(args.authorization.read_bytes(), verifier, source_sha=signer)
        for name in ("migration-verify.sql", "v23-cutover-readiness.sql"):
            reviewed = run(["git", "-C", str(repository), "show", f"{sha}:infra/database/{name}"])
            if (HERE / name).read_bytes() != reviewed:
                raise InvalidRelease(f"installed DB01 checks differ from the approved commit: {name}")

        journal = Journal(journal_path)
        if journal.state(predecessor, SERVICE) != "DEPLOYED":
            raise InvalidRelease("the predecessor is not deployed in the existing DB01 journal")
        release = ReviewedDB01Release(manifest, predecessor, repository, journal, signer=signer)
        release.verify_history(json.loads(psql(container, database, "BEGIN READ ONLY;\n" + HISTORY + "ROLLBACK;\n")))
        verify_applied(container, database, predecessor, verify_catalog=False)
        fence = WriteFence(container, database, state, sha, partial(verify_applied, container, database, manifest))
        checked = now()
        require_eligible(manifest, SERVICE, approval, {}, observed_at=checked, now=checked)
        journal.add_manifest(manifest)
        journal.add_authorization(approval)
        apply(container, database, state, {**release.prefix, **release.batch}, sha,
              service_checks=fence, identity=identity, reviewed_release=release)
        journal.verifying(manifest, SERVICE)
        print(f"DB01 release {manifest.sequence} verified. Observe and register its signed receipt.")


if __name__ == "__main__":
    main()
