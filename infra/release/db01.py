"""Bind an independently approved DB01 release to an append-only SQL batch."""

from datetime import datetime, timezone
import json
from pathlib import Path
import re

from .contract import InvalidRelease, Migrations, read_manifest, read_receipt
from .db_revision import protected_history
from .publish_teamdev_v22 import (
    MIGRATION_CD_JOB, encode, first_dev_push, github, require_current_dev, require_migration_checks,
)
from migrate_v21 import MAX_SQL_BYTES, MIGRATIONS, git_plan, pending, run


SERVICE = "DB01"
DATABASE = "rag_v21_teamdev"
RELEASES = "infra/database/releases"


def db_target(manifest):
    target = manifest.target(SERVICE)
    if len(manifest.targets) != 1 or manifest.risk != "high" or target.requires or not isinstance(target.artifact, Migrations):
        raise InvalidRelease("expected an independent, single-target DB01 migration release")
    return target


def deployed_predecessor(manifest_bytes, receipt_bytes, verifier):
    manifest = read_manifest(manifest_bytes, verifier)
    target = db_target(manifest)
    receipt = read_receipt(receipt_bytes, verifier)
    if (receipt.service, receipt.sequence, receipt.manifest_hash, receipt.artifact_key, receipt.provides, receipt.status) != (
        SERVICE, manifest.sequence, manifest.digest, target.artifact_key, target.provides, "DEPLOYED",
    ):
        raise InvalidRelease("expected the predecessor's signed deployed receipt")
    return manifest


def require_checks(sha, *, repository=None, signer=None):
    repository = Path.cwd() if repository is None else repository
    signer = sha if signer is None else signer
    tip, base = protected_history(repository, github("branches/dev"), sha, signer, select_push=first_dev_push)
    # A Discord-only push has a successful changes job, but no migration
    # rehearsal. Require the original rehearsal separately, never accept skipped.
    for revision in dict.fromkeys((sha, signer, tip)):
        if revision != base:
            require_migration_checks(revision, cd_job="Check trusted dev migration changes", dev_sha=tip)
    require_migration_checks(base, cd_job=MIGRATION_CD_JOB, dev_sha=tip)
    require_current_dev(tip)
    return tip


def entries(plan):
    return tuple((version, f"{MIGRATIONS}/{name}", digest) for version, (name, digest, _) in plan.items())


def history_for(plan):
    return {version: list(record[:2]) for version, record in plan.items()}


def release_file(repository, source, path, *, optional=False):
    git = ["git", "-C", str(repository)]
    listing = run(git + ["ls-tree", "-z", source, "--", path])
    if optional and not listing:
        return b""
    if not listing.startswith(b"100644 blob ") or not listing.endswith(b"\t" + path.encode() + b"\0"):
        raise InvalidRelease(f"expected a regular tracked release file: {path}")
    raw = run(git + ["cat-file", "blob", f"{source}:{path}"])
    if not raw.strip() or len(raw) > MAX_SQL_BYTES or b"\0" in raw or b"\r" in raw:
        raise InvalidRelease(f"expected a nonempty UTF-8/LF release file: {path}")
    raw.decode("utf-8")
    return raw


def reviewed_batch(repository, source, contract, predecessor):
    if not re.fullmatch(r"rag-v[0-9]+\.[0-9]+(?:\.[0-9]+)?", contract):
        raise InvalidRelease("invalid DB01 release contract name")
    candidate = git_plan(repository, source)
    run(["git", "-C", str(repository), "merge-base", "--is-ancestor", predecessor.source_sha, source])
    previous = db_target(predecessor).artifact.entries
    source_plan = git_plan(repository, predecessor.source_sha)
    last = previous[-1][0]
    prefix = {version: record for version, record in source_plan.items() if version <= last}
    if entries(prefix)[-len(previous):] != previous:
        raise InvalidRelease("predecessor SQL differs from its signed manifest")
    remaining = pending(candidate, history_for(prefix))
    path = f"{RELEASES}/{contract}"
    versions = json.loads(release_file(repository, source, path + ".json"))
    if (not isinstance(versions, list) or not versions or len(versions) > 100
            or versions != list(remaining)[:len(versions)]):
        raise InvalidRelease("reviewed migrations must be the next contiguous batch")
    batch = {version: remaining[version] for version in versions}
    prepare = release_file(repository, source, path + ".prepare.sql", optional=True)
    return prefix, batch, prepare


def manifest_bytes(source, contract, predecessor, batch):
    return encode({
        "schema_version": 1, "environment": "teamdev", "risk": "high",
        "sequence": predecessor.sequence + 1, "previous_manifest_sha256": predecessor.digest, "source_sha": source,
        "targets": [{
            "service": SERVICE, "provides": [contract], "requires": [],
            "artifact": {"migrations": [{"version": version, "path": path, "sha256": digest}
                                        for version, path, digest in entries(batch)]},
        }],
    })


def now():
    return datetime.now(timezone.utc)


class ReviewedDB01Release:
    def __init__(self, manifest, previous, repository, journal, *, signer):
        target = db_target(manifest)
        if len(target.provides) != 1 or (manifest.sequence, manifest.previous_hash) != (previous.sequence + 1, previous.digest):
            raise InvalidRelease("manifest must follow the deployed predecessor and provide one DB contract")
        self.repository = repository
        self.signer = signer
        self.prefix, self.batch, self.prepare = reviewed_batch(repository, manifest.source_sha, next(iter(target.provides)), previous)
        if entries(self.batch) != target.artifact.entries:
            raise InvalidRelease("manifest differs from the reviewed SQL batch")
        self.manifest = manifest
        self.journal = journal

    def verify_history(self, history):
        if history != history_for(self.prefix):
            raise InvalidRelease("live history differs from the predecessor's applied prefix")

    def verify_plan(self, database, sha, changes):
        if (database, sha, entries(changes)) != (DATABASE, self.manifest.source_sha, entries(self.batch)):
            raise InvalidRelease("pending SQL differs from the approved DB01 release")

    def check_approval(self):
        checked = now()
        self.journal.check_authorization(self.manifest, SERVICE, {}, observed_at=checked, now=checked)

    def reserve(self):
        # Recheck after the backup and isolated restore, just before applying.
        require_checks(self.manifest.source_sha, repository=self.repository, signer=self.signer)
        checked = now()
        if not self.journal.start(self.manifest, SERVICE, {}, observed_at=checked, now=checked):
            raise InvalidRelease("the approved DB01 release is no longer pending")
