"""Publish or independently authorize a reviewed DB01 migration batch."""

import argparse
import os
from pathlib import Path

from .contract import GitHubAttestations, InvalidRelease, read_manifest
from .db01 import SERVICE, db_target, deployed_predecessor, manifest_bytes, now, require_checks, reviewed_batch
from .publish_db_receipt import download_document
from .publish_teamdev_v22 import (
    MIGRATION_CD_JOB, authorization_bytes, require_current_dev, require_release_run, require_review,
    reviewer_policy, write_release_document,
)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    operations = parser.add_subparsers(dest="mode", required=True)
    publish = operations.add_parser("manifest")
    for name in ("contract", "predecessor_run", "predecessor_artifact", "receipt_run"):
        publish.add_argument(name)
    publish.add_argument("output", type=Path)
    for mode in ("preflight", "authorization"):
        approval = operations.add_parser(mode)
        approval.add_argument("manifest_run")
        approval.add_argument("--sequence", type=int)
        if mode == "authorization":
            approval.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()

    sha = os.environ["GITHUB_SHA"]
    workflow = "release.yml" if args.mode == "manifest" else "release-approval.yml"
    run = require_release_run(sha, os.environ["GITHUB_RUN_ID"], (workflow,))
    if run["event"] != "workflow_dispatch":
        raise InvalidRelease("DB01 releases must be explicitly requested")
    require_current_dev(sha)
    verifier = GitHubAttestations()

    if args.mode == "manifest":
        predecessor = deployed_predecessor(
            download_document(args.predecessor_run, "release.yml", args.predecessor_artifact, "manifest.json"),
            download_document(args.receipt_run, "release-receipts.yml", "db01-release-receipt", "receipt.json"),
            verifier,
        )
        _, batch, _ = reviewed_batch(Path.cwd(), sha, args.contract, predecessor)
        document = manifest_bytes(sha, args.contract, predecessor, batch)
        write_release_document(sha, args.output, document, cd_job=MIGRATION_CD_JOB)
        return

    manifest = read_manifest(download_document(args.manifest_run, "release.yml", "db01-manifest", "manifest.json"), verifier)
    if manifest.source_sha != sha:
        raise InvalidRelease("manifest must match the current protected dev SHA")
    target = db_target(manifest)
    sequence = manifest.sequence if args.sequence is None else args.sequence
    if not manifest.sequence <= sequence <= 2**53 - 1:
        raise InvalidRelease("invalid next authorization sequence")
    if args.mode == "preflight":
        require_checks(sha)
        reviewer_policy()
        with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as summary:
            print(f"{SERVICE} release {manifest.sequence}, authorization {sequence}, dev `{sha}`", file=summary)
            print(f"Manifest SHA-256 `{manifest.digest}`; predecessor `{manifest.previous_hash}`", file=summary)
            for version, path, digest in target.artifact.entries:
                print(f"- `{version}` `{path}` `{digest}`", file=summary)
        return
    require_review(run)
    document = authorization_bytes(manifest, now(), sequence=sequence)
    write_release_document(sha, args.output, document, cd_job=MIGRATION_CD_JOB)


if __name__ == "__main__":
    main()
