import json
import subprocess
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from .contract import (
    GitHubAttestations,
    InvalidRelease,
    read_authorization,
    read_db_history,
    read_db_resolution,
    read_manifest,
    read_receipt,
    require_eligible,
)
from .journal import Journal


NOW = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
SOURCE = "1" * 40
APP_IMAGE = "ghcr.io/encore-ai-campus/mlo01-final-1team/rag-api"
PIPE_IMAGE = "ghcr.io/encore-ai-campus/mlo01-final-1team/upmutok-pipe"
DB_IDENTITY = {"database": "rag_v21_teamdev", "oid": 16384, "system_identifier": "329159267"}


def document(**fields):
    return json.dumps({"schema_version": 1, "environment": "teamdev", **fields}).encode("utf-8")


def application(service="APP01", image=APP_IMAGE, digest="a", provides=("app-api-v1",), requires=()):
    return {
        "service": service,
        "artifact": {"image": image, "digest": "sha256:" + digest * 64},
        "provides": list(provides),
        "requires": list(requires),
    }


def database(version="20261202_01"):
    return {
        "service": "DB01",
        "artifact": {"migrations": [{
            "version": version,
            "path": f"infra/database/migrations/v2.1/{version}_rag_v22.sql",
            "sha256": "2" * 64,
        }]},
        "provides": ["db-v2.2"],
        "requires": [],
    }


class ReleaseTest(unittest.TestCase):
    def setUp(self):
        self.verifier = Mock()

    def manifest(self, *targets, sequence=1, previous=None, risk="normal"):
        return read_manifest(document(
            sequence=sequence, previous_manifest_sha256=previous,
            source_sha=SOURCE, risk=risk, targets=list(targets),
        ), self.verifier)

    def authorization(self, release, service="APP01", sequence=1, decision="deploy", mode="protected-dev"):
        return read_authorization(document(
            sequence=sequence, manifest_sha256=release.digest, service=service,
            decision=decision, mode=mode, issued_at="2026-12-08T11:00:00Z", expires_at="2026-12-08T14:00:00Z",
        ), self.verifier)

    def receipt(self, release, service="APP01", status="DEPLOYED", **overrides):
        target = release.target(service)
        return read_receipt(document(**{
            "manifest_sha256": release.digest, "sequence": release.sequence, "service": service,
            "artifact_key": target.artifact_key, "observed_at": "2026-12-08T11:59:00Z",
            "status": status, "provides": sorted(target.provides), **overrides,
        }), self.verifier)

    def test_verification_binds_the_actual_bytes_and_workflow(self):
        release = self.manifest(application())
        raw, purpose = self.verifier.verify.call_args.args
        self.assertEqual(purpose, "manifest")
        self.assertEqual(self.verifier.verify.call_args.kwargs["source_sha"], release.source_sha)
        with patch("infra.release.contract.subprocess.run") as run:
            def verify(command, **options):
                self.assertEqual(Path(command[3]).read_bytes(), raw)
                self.assertTrue(options["check"])
                self.assertEqual(command[command.index("--source-digest") + 1], SOURCE)
                self.assertEqual(command[command.index("--source-ref") + 1], "refs/heads/dev")
                self.assertEqual(
                    command[command.index("--signer-workflow") + 1],
                    "encore-ai-campus/MLO01-FINAL-1TEAM/.github/workflows/release.yml",
                )
                self.assertIn("--deny-self-hosted-runners", command)

            run.side_effect = verify
            GitHubAttestations().verify(raw, "manifest", source_sha=SOURCE)
            run.side_effect = subprocess.CalledProcessError(1, "gh")
            with self.assertRaisesRegex(InvalidRelease, "attestation verification failed"):
                read_manifest(raw, GitHubAttestations())

    def test_rejects_ambiguous_inputs_and_wrong_artifacts(self):
        with self.assertRaisesRegex(InvalidRelease, "duplicate JSON field"):
            read_manifest(b'{"sequence":1,"sequence":2}', self.verifier)
        with self.assertRaisesRegex(InvalidRelease, "does not belong"):
            self.manifest(application(image=PIPE_IMAGE))
        with self.assertRaisesRegex(InvalidRelease, "migration path"):
            wrong = database()
            wrong["artifact"]["migrations"][0]["path"] = "infra/database/migrations/v2.1/../not-reviewed.sql"
            self.manifest(wrong, risk="high")
        with self.assertRaisesRegex(InvalidRelease, "high-risk"):
            self.manifest(database())
        with self.assertRaisesRegex(InvalidRelease, "cyclic"):
            app = application(requires=({"service": "PIPE01", "contract": "pipe-v1", "same_release": True},))
            pipe = application("PIPE01", PIPE_IMAGE, provides=("pipe-v1",), requires=(
                {"service": "APP01", "contract": "app-api-v1", "same_release": True},
            ))
            self.manifest(app, pipe)

    def test_dependency_needs_current_success_from_exact_artifact(self):
        pipe = application("PIPE01", PIPE_IMAGE, requires=(
            {"service": "APP01", "contract": "app-api-v1", "same_release": True},
        ))
        release = self.manifest(application(), pipe)
        authorization = self.authorization(release, "PIPE01")

        def eligible(receipt, observed_at=NOW):
            require_eligible(release, "PIPE01", authorization, {"APP01": receipt}, observed_at=observed_at, now=NOW)

        eligible(self.receipt(release))
        for evidence in (
            self.receipt(release, status="FAILED"),
            self.receipt(release, observed_at="2026-12-08T11:10:00Z"),
            self.receipt(release, artifact_key="image:sha256:" + "e" * 64),
            self.receipt(release, manifest_sha256="8" * 64),
        ):
            with self.subTest(evidence=evidence), self.assertRaises(InvalidRelease):
                eligible(evidence)
        with self.assertRaisesRegex(InvalidRelease, "approval feed is stale"):
            eligible(self.receipt(release), NOW - timedelta(minutes=6))

    def test_high_risk_rejects_automatic_approval_and_expiry(self):
        release = self.manifest(database(), risk="high")
        automatic = self.authorization(release, "DB01")
        with self.assertRaisesRegex(InvalidRelease, "separate approval"):
            require_eligible(release, "DB01", automatic, {}, observed_at=NOW, now=NOW)
        manual = self.authorization(release, "DB01", mode="independent")
        require_eligible(release, "DB01", manual, {}, observed_at=NOW, now=NOW)
        with self.assertRaisesRegex(InvalidRelease, "expired"):
            require_eligible(release, "DB01", manual, {}, observed_at=manual.expires_at, now=manual.expires_at)

    def test_journal_enforces_continuity_and_sticky_hold(self):
        first = self.manifest(application())
        third = self.manifest(application(), sequence=3, previous=first.digest)
        with tempfile.TemporaryDirectory() as directory:
            journal = Journal(Path(directory) / "release.db")
            self.assertTrue(journal.add_manifest(first))
            self.assertFalse(journal.add_manifest(first))
            with self.assertRaisesRegex(InvalidRelease, "history changed"):
                journal.add_manifest(self.manifest(application(digest="b")))
            with self.assertRaisesRegex(InvalidRelease, "history has a gap"):
                journal.add_manifest(third)
            approved = self.authorization(first)
            self.assertTrue(journal.add_authorization(approved))
            self.assertFalse(journal.add_authorization(approved))
            with self.assertRaisesRegex(InvalidRelease, "history has a gap"):
                journal.add_authorization(self.authorization(first, sequence=3))
            journal.add_authorization(self.authorization(first, sequence=2, decision="hold", mode="independent"))
            with self.assertRaisesRegex(InvalidRelease, "held"):
                journal.start(first, "APP01", {}, observed_at=NOW, now=NOW)
            with self.assertRaisesRegex(InvalidRelease, "independent approval"):
                journal.add_authorization(self.authorization(first, sequence=3))
            journal.add_authorization(self.authorization(first, sequence=3, mode="independent"))
            self.assertTrue(journal.start(first, "APP01", {}, observed_at=NOW, now=NOW))

    def test_journal_serializes_attempts_and_blocks_failed_digest(self):
        first = self.manifest(application())
        second = self.manifest(application(), sequence=2, previous=first.digest)
        third = self.manifest(application(digest="b"), sequence=3, previous=second.digest)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "release.db"
            journal = Journal(path)
            for number, release in enumerate((first, second, third), start=1):
                journal.add_manifest(release)
                journal.add_authorization(self.authorization(release, sequence=number))

            def attempt(_):
                return journal.start(first, "APP01", {}, observed_at=NOW, now=NOW)

            with ThreadPoolExecutor(max_workers=8) as workers:
                self.assertEqual(sum(workers.map(attempt, range(8))), 1)
            reopened = Journal(path)
            with self.assertRaisesRegex(InvalidRelease, "requires completion"):
                reopened.start(third, "APP01", {}, observed_at=NOW, now=NOW)
            with self.assertRaisesRegex(InvalidRelease, "cannot transition"):
                reopened.finish(first, self.receipt(first))
            reopened.verifying(first, "APP01")
            self.assertTrue(reopened.finish(first, self.receipt(first, status="ROLLED_BACK")))
            with self.assertRaisesRegex(InvalidRelease, "prior failed"):
                reopened.start(second, "APP01", {}, observed_at=NOW, now=NOW)
            self.assertTrue(reopened.start(third, "APP01", {}, observed_at=NOW, now=NOW))
            self.assertEqual(reopened.state(second, "APP01"), "SUPERSEDED")

    def db_recovery_proof(self, release, entries=()):
        return read_db_history(document(
            database="rag_v21_teamdev", oid=16384, system_identifier="329159267",
            sequence=release.sequence, manifest_sha256=release.digest,
            artifact_key=release.target("DB01").artifact_key,
            observed_at="2026-12-08T11:59:00Z",
            migrations=[{"version": version, "sha256": digest} for version, digest in entries],
        ), self.verifier)

    def db_resolution(self, release, proof, successor=None):
        return read_db_resolution(document(
            manifest_sha256=release.digest, history_sha256=proof.digest,
            successor_manifest_sha256=successor.digest if successor else None,
            mode="independent", issued_at="2026-12-08T11:59:00Z", expires_at="2026-12-08T14:00:00Z",
        ), self.verifier)

    def test_failed_db_release_with_verified_commit_can_be_reconciled(self):
        release = self.manifest(database(), risk="high")
        proof = self.db_recovery_proof(release, [("20261202_01", "2" * 64)])
        approval = self.db_resolution(release, proof)
        with tempfile.TemporaryDirectory() as directory:
            journal = Journal(Path(directory) / "release.db")
            journal.add_manifest(release)
            journal.add_authorization(self.authorization(release, "DB01", mode="independent"))
            journal.start(release, "DB01", {}, observed_at=NOW, now=NOW)
            journal.finish(release, self.receipt(release, "DB01", status="FAILED"))
            with self.assertRaisesRegex(InvalidRelease, "enrolled database"):
                journal.reconcile_db(release, proof, approval, identity={**DB_IDENTITY, "oid": 16385}, now=NOW)
            with self.assertRaisesRegex(InvalidRelease, "stale"):
                journal.reconcile_db(release, proof, approval, identity=DB_IDENTITY, now=NOW + timedelta(minutes=7))
            self.assertTrue(journal.reconcile_db(release, proof, approval, identity=DB_IDENTITY, now=NOW))
            self.assertFalse(journal.reconcile_db(release, proof, approval, identity=DB_IDENTITY, now=NOW))
            self.assertEqual(journal.state(release, "DB01"), "DEPLOYED")

    def test_committed_db_release_still_deploying_uses_independent_recovery(self):
        release = self.manifest(database(), risk="high")
        proof = self.db_recovery_proof(release, [("20261202_01", "2" * 64)])
        approval = self.db_resolution(release, proof)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "release.db"
            journal = Journal(path)
            journal.add_manifest(release)
            journal.add_authorization(self.authorization(release, "DB01", mode="independent"))
            self.assertTrue(journal.start(release, "DB01", {}, observed_at=NOW, now=NOW))

            reopened = Journal(path)
            self.assertEqual(reopened.state(release, "DB01"), "DEPLOYING")
            self.assertFalse(reopened.start(release, "DB01", {}, observed_at=NOW, now=NOW))
            with self.assertRaisesRegex(InvalidRelease, "cannot transition"):
                reopened.finish(release, self.receipt(release, "DB01"))
            with self.assertRaisesRegex(InvalidRelease, "not awaiting recovery"):
                reopened.reconcile_db(release, proof, approval, identity=DB_IDENTITY, now=NOW)

            reopened.finish(release, self.receipt(release, "DB01", status="RECOVERY_REQUIRED"))
            self.assertTrue(reopened.reconcile_db(release, proof, approval, identity=DB_IDENTITY, now=NOW))
            self.assertEqual(reopened.state(release, "DB01"), "DEPLOYED")

    def test_revoked_db_release_resumes_through_exact_pending_replacement(self):
        original = self.manifest(database(), risk="high")
        replacement = self.manifest(database(), sequence=2, previous=original.digest, risk="high")
        future = self.manifest(database("20261203_01"), sequence=3, previous=replacement.digest, risk="high")
        proof = self.db_recovery_proof(original)
        approval = self.db_resolution(original, proof, replacement)
        with tempfile.TemporaryDirectory() as directory:
            journal = Journal(Path(directory) / "release.db")
            for release in (original, replacement, future):
                journal.add_manifest(release)
            journal.add_authorization(self.authorization(original, "DB01", decision="revoke", mode="independent"))
            journal.add_authorization(self.authorization(replacement, "DB01", sequence=2, mode="independent"))
            journal.add_authorization(self.authorization(future, "DB01", sequence=3, mode="independent"))
            with self.assertRaisesRegex(InvalidRelease, "earlier database release"):
                journal.start(replacement, "DB01", {}, observed_at=NOW, now=NOW)
            bad_proof = self.db_recovery_proof(original, [("20261202_01", "9" * 64)])
            with self.assertRaisesRegex(InvalidRelease, "partly matches"):
                journal.reconcile_db(
                    original, bad_proof, self.db_resolution(original, bad_proof, replacement),
                    identity=DB_IDENTITY, successor=replacement, now=NOW,
                )
            with self.assertRaisesRegex(InvalidRelease, "approved replacement"):
                journal.reconcile_db(original, proof, approval, identity=DB_IDENTITY, successor=future, now=NOW)
            self.assertTrue(journal.reconcile_db(
                original, proof, approval, identity=DB_IDENTITY, successor=replacement, now=NOW,
            ))
            self.assertEqual(journal.state(original, "DB01"), "SUPERSEDED")
            with self.assertRaisesRegex(InvalidRelease, "earlier database release"):
                journal.start(future, "DB01", {}, observed_at=NOW, now=NOW)
            self.assertTrue(journal.start(replacement, "DB01", {}, observed_at=NOW, now=NOW))

    def test_failed_db_release_cannot_replace_sql_with_newer_batch(self):
        original = self.manifest(database(), risk="high")
        replacement = self.manifest(database("20261203_01"), sequence=2, previous=original.digest, risk="high")
        proof = self.db_recovery_proof(original)
        with tempfile.TemporaryDirectory() as directory:
            journal = Journal(Path(directory) / "release.db")
            journal.add_manifest(original)
            journal.add_manifest(replacement)
            journal.add_authorization(self.authorization(original, "DB01", mode="independent"))
            journal.start(original, "DB01", {}, observed_at=NOW, now=NOW)
            journal.finish(original, self.receipt(original, "DB01", status="FAILED"))
            with self.assertRaisesRegex(InvalidRelease, "preserve the original migration"):
                journal.reconcile_db(
                    original, proof, self.db_resolution(original, proof, replacement),
                    identity=DB_IDENTITY, successor=replacement, now=NOW,
                )
            self.assertEqual(journal.state(original, "DB01"), "FAILED")

    def test_journal_refuses_to_skip_database_release(self):
        first = self.manifest(database(), risk="high")
        second = self.manifest(database("20261203_01"), sequence=2, previous=first.digest, risk="high")
        with tempfile.TemporaryDirectory() as directory:
            journal = Journal(Path(directory) / "release.db")
            for number, release in enumerate((first, second), start=1):
                journal.add_manifest(release)
                journal.add_authorization(self.authorization(release, "DB01", number, mode="independent"))
            with self.assertRaisesRegex(InvalidRelease, "earlier database release"):
                journal.start(second, "DB01", {}, observed_at=NOW, now=NOW)
            journal.start(first, "DB01", {}, observed_at=NOW, now=NOW)
            journal.verifying(first, "DB01")
            journal.finish(first, self.receipt(first, "DB01"))
            self.assertTrue(journal.start(second, "DB01", {}, observed_at=NOW, now=NOW))
