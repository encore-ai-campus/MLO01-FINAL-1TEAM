"""Create and check the narrowly scoped DB01 v2.3 release documents."""

import json

from .contract import GitHubAttestations, InvalidRelease, read_authorization, read_manifest, read_receipt, require_eligible
from .publish_teamdev_v22 import authorization_bytes, encode
from release_policy import ReviewedTeamdevV22Release, ReviewedTeamdevV23Increment


def manifest_bytes(sha, predecessor_raw, predecessor_receipt, verifier):
    previous = read_manifest(predecessor_raw, verifier)
    receipt = read_receipt(predecessor_receipt, verifier)
    if (
        previous.sequence != 1 or previous.digest != ReviewedTeamdevV23Increment.predecessor
        or len(previous.targets) != 1 or previous.target("DB01").artifact.entries != ReviewedTeamdevV22Release.entries
        or (receipt.service, receipt.sequence, receipt.manifest_hash, receipt.artifact_key, receipt.provides,
            receipt.status) != (
                "DB01", 1, previous.digest, previous.target("DB01").artifact_key,
                previous.target("DB01").provides, "DEPLOYED",
        )
    ):
        raise InvalidRelease("expected the signed successful receipt of the approved v2.2 release")
    return encode({
        "schema_version": 1, "environment": "teamdev", "sequence": 2,
        "previous_manifest_sha256": previous.digest, "source_sha": sha, "risk": "high",
        "targets": [{
            "service": "DB01", "provides": ["rag-v2.3"], "requires": [],
            "artifact": {"migrations": [{"version": version, "path": path, "sha256": digest}
                                        for version, path, digest in ReviewedTeamdevV23Increment.entries]},
        }],
    })


def authorize(manifest, now):
    if manifest.sequence != 2 or manifest.previous_hash != ReviewedTeamdevV23Increment.predecessor:
        raise InvalidRelease("unexpected predecessor for the v2.3 authorization")
    document = json.loads(authorization_bytes(manifest, now))
    document["sequence"] = 2
    return encode(document)


def verify_documents(raw, evidence, approval, previous_raw, previous_receipt, sha, *, now):
    verifier = GitHubAttestations()
    if raw != manifest_bytes(sha, previous_raw, previous_receipt, verifier):
        raise InvalidRelease("v2.3 release differs from the protected dev batch")
    manifest = ReviewedTeamdevV23Increment(raw, evidence, None, {}, now).manifest
    authorization = read_authorization(approval, verifier, source_sha=sha)
    if authorization.sequence != 2 or authorization.mode != "independent":
        raise InvalidRelease("separate v2.3 execution approval is required")
    require_eligible(manifest, "DB01", authorization, {}, observed_at=now, now=now)
    return manifest, authorization
