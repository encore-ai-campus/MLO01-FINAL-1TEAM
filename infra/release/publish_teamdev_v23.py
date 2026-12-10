"""Publish the approved v2.3-only successor to the DB01 v2.2 release."""

import argparse
from datetime import datetime, timezone
import os
from pathlib import Path

from .contract import GitHubAttestations, InvalidRelease
from .publish_db_receipt import download_document
from .publish_teamdev_v22 import require_current_dev, require_migration_checks, require_release_run, require_review, reviewer_policy, wait_for
from .v23_documents import authorize, manifest_bytes
from release_policy import ReviewedTeamdevV23Increment


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("manifest", "preflight", "authorization"))
    parser.add_argument("evidence", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("receipt_run")
    args = parser.parse_args()
    sha = os.environ["GITHUB_SHA"]
    expected_workflow = "release.yml" if args.mode == "manifest" else "release-approval.yml"
    run = require_release_run(sha, os.environ["GITHUB_RUN_ID"], (expected_workflow,))
    if run["event"] != "workflow_dispatch":
        raise InvalidRelease("v2.3 must be explicitly requested")
    require_current_dev(sha)
    previous = download_document("48478006683", "release.yml", "db01-v22-manifest", "manifest.json")
    receipt = download_document(args.receipt_run, "release-receipts.yml", "db01-release-receipt", "receipt.json")
    verifier = GitHubAttestations()
    raw = manifest_bytes(sha, previous, receipt, verifier)
    evidence = args.evidence.read_bytes()
    if args.mode == "manifest":
        wait_for(lambda: require_migration_checks(sha))
        verifier.verify(evidence, "db-revalidation", source_sha=sha)
        require_current_dev(sha)
        args.output.write_bytes(raw)
        return
    if args.mode == "preflight":
        reviewer_policy()
        release = wait_for(lambda: ReviewedTeamdevV23Increment(raw, evidence, None, {}, None))
        with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as summary:
            print(f"Review DB01 rag_v21_teamdev, v2.3 only, dev {sha}, "
                  f"manifest SHA-256 {release.manifest.digest}", file=summary)
        return
    require_review(run)
    manifest = ReviewedTeamdevV23Increment(raw, evidence, None, {}, None).manifest
    require_migration_checks(sha)
    require_current_dev(sha)
    args.output.write_bytes(authorize(manifest, datetime.now(timezone.utc)))


if __name__ == "__main__":
    main()
