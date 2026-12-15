"""Issue an independently reviewed DB01 outcome for an attested manifest."""

import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import os
from pathlib import Path
import subprocess
import tempfile

from .contract import GitHubAttestations, InvalidRelease, MAX_SIZE, REPO, parse_receipt, read_manifest
from .db_revision import protected_history
from .publish_teamdev_v22 import github, require_current_dev, require_release_run, require_review


def download_document(run_id, workflow, artifact, filename):
    if not run_id.isascii() or not run_id.isdecimal():
        raise InvalidRelease("invalid artifact run ID")
    run = github(f"actions/runs/{run_id}")
    if (
        run["head_branch"] != "dev" or run["status"] != "completed" or run["conclusion"] != "success"
        or run["repository"]["full_name"] != REPO or run["head_repository"]["full_name"] != REPO
        or run["path"].split("@", 1)[0] != f".github/workflows/{workflow}"
    ):
        raise InvalidRelease("unexpected artifact producer")
    with tempfile.TemporaryDirectory() as directory:
        subprocess.run(["gh", "run", "download", run_id, "--repo", REPO, "--name", artifact,
                        "--dir", directory], check=True, timeout=60)
        with (Path(directory) / filename).open("rb") as artifact_file:
            return artifact_file.read(MAX_SIZE + 1)


def validate_outcome(raw, manifest_raw, verifier, *, now):
    manifest = read_manifest(manifest_raw, verifier)
    receipt = parse_receipt(raw)
    target = manifest.target("DB01")
    if (
        receipt.service != "DB01" or len(manifest.targets) != 1
        or (receipt.sequence, receipt.manifest_hash, receipt.artifact_key)
        != (manifest.sequence, manifest.digest, target.artifact_key)
        or (receipt.status == "DEPLOYED" and receipt.provides != target.provides)
        or (receipt.status != "DEPLOYED" and receipt.provides)
        or not timedelta(0) <= now - receipt.observed_at <= timedelta(days=7)
    ):
        raise InvalidRelease("outcome must match the attested DB01 release")
    return receipt


def require_receipt_revision(sha):
    # Keep the attested outcome bound to its manifest. Only the interval
    # since this receipt workflow started is relevant here.
    tip, _ = protected_history(Path.cwd(), github("branches/dev"), sha)
    require_current_dev(tip)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("preflight", "publish"))
    parser.add_argument("receipt", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("manifest_run")
    parser.add_argument("manifest_artifact")
    args = parser.parse_args()
    sha = os.environ["GITHUB_SHA"]
    run = require_release_run(sha, os.environ["GITHUB_RUN_ID"], ("release-receipts.yml",))
    require_receipt_revision(sha)
    receipt_raw = args.receipt.read_bytes()
    manifest_raw = download_document(args.manifest_run, "release.yml", args.manifest_artifact, "manifest.json")
    receipt = validate_outcome(receipt_raw, manifest_raw, GitHubAttestations(), now=datetime.now(timezone.utc))
    if args.mode == "preflight":
        with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as summary:
            print("Confirm the live DB01 audit and backup evidence before approving this receipt.", file=summary)
            print(f"DB01 release {receipt.sequence}, {receipt.manifest_hash}, {receipt.status}, "
                  f"observed {receipt.observed_at.isoformat()}", file=summary)
            print(f"Exact report SHA-256: `{hashlib.sha256(receipt_raw).hexdigest()}`", file=summary)
        return
    require_review(run)
    require_receipt_revision(sha)
    args.output.write_bytes(receipt_raw)


if __name__ == "__main__":
    main()
