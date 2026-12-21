"""Eligibility checks shared by isolated CI and the installed DB01 service."""

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path

from migrate_v21 import MIGRATIONS, git_plan, pending


# Known incompatible candidates. Reopening them requires reviewing this policy
# with the fixed worker/backend contract and reinstalling the reviewed DB01 code.
HELD_VERSIONS = frozenset({"20261202_01", "20261203_01"})


def verify_release(changes):
    for version, (name, _, _) in changes.items():
        if version in HELD_VERSIONS or "rag_v23" in name:
            raise ValueError(f"Release held: {name}; receipt, publication and definer contract unresolved")


BASELINE_SHA = "7c6d99ad50077335b311da5527098b949ad9119d"
REVIEWED_SHA = "7ed5823b32bafbec6ee725fbc1d55026ad3ca230"
TEAM_DATABASE = "rag_v21_teamdev"
TEAM_V23 = (
    ("20261202_01", f"{MIGRATIONS}/20261202_01_rag_v22.sql",
     "e21a89ed3ac5b783b8635fe69b75f8c927a569e934dca573e2adc9a06f4dc570"),
    ("20261203_01", f"{MIGRATIONS}/20261203_01_rag_v23.sql",
     "8630ee7e40f2b07674b70d30588953a2f9d7bc828e58ec0373e4145697a1da2f"),
)


TEAM_V22 = TEAM_V23[:1]


class ReviewedTeamdevRelease:
    """Authorize the exact v2.3 batch using the shared release journal and GitHub evidence."""

    entries = TEAM_V23
    prepare = b""

    def __init__(self, manifest_bytes, evidence_bytes, journal, receipts, observed_at):
        from infra.release.contract import GitHubAttestations, read_manifest

        verifier = GitHubAttestations()
        manifest = read_manifest(manifest_bytes, verifier)
        if (manifest.risk != "high" or len(manifest.targets) != 1
                or manifest.target("DB01").artifact.entries != self.entries):
            raise ValueError("Release held: unexpected teamdev migration manifest")
        expected = {
            "schema_version": 1, "target": TEAM_DATABASE, "source_sha": manifest.source_sha,
            "migration_sha": REVIEWED_SHA, "baseline_sha": BASELINE_SHA,
            "migrations": [{"version": version, "path": path, "sha256": digest}
                           for version, path, digest in TEAM_V23],
        }
        if evidence_bytes != (json.dumps(expected, sort_keys=True, separators=(",", ":")) + "\n").encode():
            raise ValueError("Release held: revalidation evidence differs from the reviewed batch")
        verifier.verify(evidence_bytes, "db-revalidation", source_sha=manifest.source_sha)
        self.manifest = manifest
        self.journal = journal
        self.receipts = receipts
        self.observed_at = observed_at

    def verify_plan(self, database, sha, changes):
        entries = tuple((version, f"{MIGRATIONS}/{name}", digest)
                        for version, (name, digest, _) in changes.items())
        if (database, sha, entries) != (TEAM_DATABASE, self.manifest.source_sha, self.entries):
            raise ValueError("Release held: target, source, order or checksums differ")

    def verify_history(self, history):
        if history:
            raise ValueError("Release held: reviewed execution accepts only the initial increment")

    def select_plan(self, plan):
        # The attestation describes the original ordered pair. No additional SQL can ride along.
        entries = tuple((version, f"{MIGRATIONS}/{name}", digest)
                        for version, (name, digest, _) in plan.items())
        if entries != TEAM_V23:
            raise ValueError("Release held: protected dev plan differs from the revalidated batch")
        return {version: plan[version] for version, _, _ in self.entries}

    def check_approval(self):
        self.journal.check_authorization(self.manifest, "DB01", self.receipts,
                                         observed_at=self.observed_at, now=datetime.now(timezone.utc))

    def reserve(self):
        if not self.journal.start(self.manifest, "DB01", self.receipts, observed_at=self.observed_at,
                                  now=datetime.now(timezone.utc)):
            raise ValueError("Release held: the approved DB batch is no longer pending")


class ReviewedTeamdevV22Release(ReviewedTeamdevRelease):
    """A separate independently approved manifest whose only migration is v2.2."""

    entries = TEAM_V22


class ReviewedTeamdevV23Increment(ReviewedTeamdevRelease):
    """Authorize only the v2.3 increment after the actual v2.2 release."""

    entries = TEAM_V23[1:]
    predecessor = "5503bbbf179af19e68b4cd27461c5f047325c763feb33f1ad0b74fcded05c9e3"

    def verify_history(self, history):
        if tuple(history) != (TEAM_V22[0][0],):
            raise ValueError("Release held: expected the reviewed v2.2 history")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if (self.manifest.sequence, self.manifest.previous_hash) != (2, self.predecessor):
            raise ValueError("Release held: expected the approved v2.2 predecessor")

    def select_plan(self, plan):
        # Keep the already-applied v2.2 prefix so pending() validates its
        # stored filename and checksum. Only the v2.3 increment may execute.
        entries = tuple((version, f"{MIGRATIONS}/{name}", digest)
                        for version, (name, digest, _) in plan.items())
        if entries != TEAM_V23:
            raise ValueError("Release held: protected dev plan differs from the revalidated batch")
        return plan


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("base")
    parser.add_argument("head")
    options = parser.parse_args()
    before = git_plan(Path.cwd(), options.base)
    candidate = git_plan(Path.cwd(), options.head)
    verify_release(pending(candidate, {version: list(item[:2]) for version, item in before.items()}))


if __name__ == "__main__":
    main()
