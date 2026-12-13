"""Exercise the signed successor's selection and preservation boundaries."""

import base64
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from . import db01
from .contract import InvalidRelease, read_manifest
from .publish_teamdev_v22 import encode
from migrate_v21 import batch_sql, read_plan


class DB01Tests(unittest.TestCase):
    def setUp(self):
        self.source = "e" * 40
        self.predecessor_source = "d" * 40
        self.verifier = Mock()
        self.plan = read_plan({
            "20261202_01_v22.sql": b"SELECT 1;\n",
            "20261203_01_v23.sql": b"SELECT 2;\n",
            "20261208_00_rag_v24.sql": b"SELECT 3;\n",
            "20261208_01_v24.sql": b"SELECT 4;\n",
            "20261209_00_later.sql": b"SELECT 5;\n",
        })
        self.prefix = dict(list(self.plan.items())[:2])
        self.batch = dict(list(self.plan.items())[2:4])
        self.prepare = b"CREATE SCHEMA sample AUTHORIZATION rag_db_migrator;\n"
        self.repo = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.raw_previous = encode({
            "schema_version": 1, "environment": "teamdev", "risk": "high", "sequence": 2,
            "previous_manifest_sha256": "b" * 64, "source_sha": self.predecessor_source,
            "targets": [{"service": "DB01", "provides": ["rag-v2.3"], "requires": [], "artifact": {
                "migrations": [dict(zip(("version", "path", "sha256"), db01.entries(self.prefix)[-1]))],
            }}],
        })
        self.previous = read_manifest(self.raw_previous, self.verifier)
        self.receipt = {
            "schema_version": 1, "environment": "teamdev", "service": "DB01", "status": "DEPLOYED", "sequence": 2,
            "manifest_sha256": self.previous.digest, "artifact_key": self.previous.target("DB01").artifact_key,
            "provides": ["rag-v2.3"], "observed_at": "2026-12-10T08:30:09Z",
        }
        self.git = self.enterContext(patch.object(db01, "run"))
        self.git_plan = self.enterContext(patch.object(db01, "git_plan", side_effect=self.source_plan))
        self.release_file = self.enterContext(patch.object(db01, "release_file", side_effect=self.release_data))
        self.versions = list(self.batch)

    def source_plan(self, _, sha):
        return self.plan if sha == self.source else self.prefix

    def release_data(self, _, source, path, *, optional=False):
        self.assertEqual(source, self.source)
        return self.prepare if optional else encode(self.versions)

    def release(self, batch=None):
        selected = self.batch if batch is None else batch
        manifest = read_manifest(db01.manifest_bytes(self.source, "rag-v2.4", self.previous, selected), self.verifier)
        return db01.ReviewedDB01Release(manifest, self.previous, self.repo, Mock())

    def test_only_the_declared_suffix_is_approved(self):
        release = self.release()
        self.assertEqual(release.manifest.sequence, 3)
        self.assertEqual(release.manifest.previous_hash, self.previous.digest)
        self.assertEqual((release.prefix, release.batch, release.prepare), (self.prefix, self.batch, self.prepare))
        self.git.assert_called_once_with(["git", "-C", str(self.repo), "merge-base", "--is-ancestor",
                                          self.predecessor_source, self.source])
        release.verify_plan(db01.DATABASE, self.source, self.batch)
        release.verify_history(db01.history_for(self.prefix))
        with self.assertRaisesRegex(InvalidRelease, "reviewed SQL batch"):
            self.release(dict(list(self.plan.items())[2:]))
        with self.assertRaisesRegex(InvalidRelease, "applied prefix"):
            release.verify_history(db01.history_for(self.plan))

    def test_reservation_checks_the_signed_source_again_after_rehearsal(self):
        release = self.release()
        release.journal.start.return_value = True
        with patch.object(db01, "require_checks", side_effect=InvalidRelease("protected dev moved")) as checks:
            with self.assertRaisesRegex(InvalidRelease, "protected dev moved"):
                release.reserve()
            checks.assert_called_once_with(self.source)
        release.journal.start.assert_not_called()
        with patch.object(db01, "require_checks") as checks:
            release.reserve()
            checks.assert_called_once_with(self.source)
        release.journal.start.assert_called_once()

    def test_already_committed_batch_is_rejected_by_the_predecessor_check(self):
        release = self.release()
        committed = db01.history_for({**self.prefix, **self.batch})
        with self.assertRaisesRegex(InvalidRelease, "applied prefix"):
            release.verify_history(committed)

    def test_gaps_and_historical_checksum_changes_are_rejected(self):
        expected = self.versions
        self.versions = expected[1:]
        with self.assertRaisesRegex(InvalidRelease, "next contiguous batch"):
            self.release()
        self.versions = expected
        first = next(iter(self.plan))
        name, _, content = self.plan[first]
        self.plan[first] = (name, "0" * 64, content)
        with self.assertRaisesRegex(ValueError, "Applied migration changed"):
            self.release()

    def test_only_the_matching_historical_receipt_can_start_a_successor(self):
        self.assertEqual(db01.deployed_predecessor(self.raw_previous, encode(self.receipt), self.verifier), self.previous)
        for replacement in ({"status": "FAILED"}, {"sequence": 1}, {"manifest_sha256": "0" * 64}):
            with self.subTest(replacement=replacement), self.assertRaisesRegex(InvalidRelease, "signed deployed receipt"):
                db01.deployed_predecessor(self.raw_previous, encode({**self.receipt, **replacement}), self.verifier)

    def test_administrative_preparation_shares_the_checked_transaction(self):
        sql = batch_sql(self.batch, db01.history_for(self.prefix), "{}", "{}", self.source, prepare=self.prepare)
        payload = base64.b64encode(self.prepare).decode("ascii")
        self.assertLess(sql.index("$history$;"), sql.index(payload))
        self.assertLess(sql.index(payload), sql.index("ALTER FUNCTION pg_temp.run_migrations"))
        self.assertLess(sql.index(payload), sql.index("COMMIT;"))
        self.assertNotIn("$prepare$", batch_sql(self.batch, {}, "{}", "{}", self.source))


if __name__ == "__main__":
    unittest.main()
