import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_reviewed_release import encode, release_inputs, runner
from release_policy import ReviewedTeamdevV23Increment, TEAM_DATABASE
from infra.release.contract import InvalidRelease, read_authorization, read_manifest, read_receipt
from infra.release.journal import Journal
from infra.release.publish_teamdev_v22 import authorization_bytes, manifest_bytes
from infra.release import publish_db_receipt, v23_documents


class V23IncrementTests(unittest.TestCase):
    def setUp(self):
        stage = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.journal = Journal(stage / "test.sqlite")
        self.source = "a" * 40
        pair, self.evidence, self.plan = release_inputs(self.source)
        self.pending = {"20261203_01": self.plan["20261203_01"]}
        self.history = {"20261202_01": list(self.plan["20261202_01"][:2])}
        self.now = datetime.now(timezone.utc).replace(microsecond=0)
        self.sig = self.enterContext(patch("infra.release.contract.GitHubAttestations"))
        self.verifier = self.sig.return_value
        self.v22 = read_manifest(manifest_bytes("3acd54b4bfba5589b1424334df614d39145fe493"), self.verifier)
        document = json.loads(pair)
        document["sequence"] = 2
        document["previous_manifest_sha256"] = self.v22.digest
        document["targets"][0]["artifact"]["migrations"] = document["targets"][0]["artifact"]["migrations"][1:]
        self.document = document

    def gate(self):
        return ReviewedTeamdevV23Increment(encode(self.document), self.evidence, self.journal, {}, self.now)

    def authorize(self, manifest, sequence):
        raw = json.loads(authorization_bytes(manifest, self.now))
        raw["sequence"] = sequence
        self.journal.add_authorization(read_authorization(encode(raw), self.verifier))

    def test_matches_only_v23_with_exact_v22_checksum_prefix(self):
        gate = self.gate()
        self.assertEqual(runner.pending(gate.select_plan(self.plan), self.history), self.pending)
        gate.verify_plan(TEAM_DATABASE, self.source, self.pending)
        with self.assertRaisesRegex(ValueError, "differ"):
            gate.verify_plan(TEAM_DATABASE, self.source, self.plan)
        with self.assertRaisesRegex(ValueError, "changed"):
            runner.pending(gate.select_plan(self.plan), {"20261202_01": [self.history["20261202_01"][0], "0" * 64]})

    def test_rejects_incorrect_v22_predecessor(self):
        self.document["previous_manifest_sha256"] = hashlib.sha256(b"unreviewed").hexdigest()
        with self.assertRaisesRegex(ValueError, "v2.2 predecessor"):
            self.gate()

    def test_previous_approval_cannot_authorize_successor(self):
        gate = self.gate()
        self.journal.add_manifest(self.v22)
        self.authorize(self.v22, 1)
        self.journal.add_manifest(gate.manifest)
        with self.assertRaisesRegex(InvalidRelease, "awaiting approval"):
            gate.check_approval()

    def test_v22_remains_blocking_until_verified_receipt_finishes(self):
        gate = self.gate()
        self.journal.add_manifest(self.v22)
        self.authorize(self.v22, 1)
        self.journal.start(self.v22, "DB01", {}, observed_at=self.now, now=self.now)
        self.journal.verifying(self.v22, "DB01")
        self.journal.add_manifest(gate.manifest)
        self.authorize(gate.manifest, 2)
        with self.assertRaisesRegex(InvalidRelease, "requires completion or recovery"):
            gate.reserve()
        receipt = encode({
            "schema_version": 1, "environment": "teamdev", "service": "DB01",
            "manifest_sha256": self.v22.digest, "sequence": 1,
            "artifact_key": self.v22.target("DB01").artifact_key,
            "provides": ["rag-v2.2"], "status": "DEPLOYED",
            "observed_at": self.now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        })
        self.journal.finish(self.v22, read_receipt(receipt, self.verifier))
        gate.reserve()

    def test_publisher_uses_signed_v22_receipt_and_emits_only_v23(self):
        previous = manifest_bytes("3acd54b4bfba5589b1424334df614d39145fe493")
        receipt = {
            "schema_version": 1, "environment": "teamdev", "service": "DB01",
            "manifest_sha256": self.v22.digest, "sequence": 1,
            "artifact_key": self.v22.target("DB01").artifact_key, "provides": ["rag-v2.2"],
            "status": "DEPLOYED", "observed_at": self.now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        raw = v23_documents.manifest_bytes(self.source, previous, encode(receipt), self.verifier)
        self.verifier.verify.assert_called_with(encode(receipt), "receipt")
        manifest = read_manifest(raw, self.verifier)
        self.assertEqual([item[0] for item in manifest.target("DB01").artifact.entries], ["20261203_01"])
        approval = json.loads(v23_documents.authorize(manifest, self.now))
        self.assertEqual((approval["sequence"], approval["manifest_sha256"]), (2, manifest.digest))
        self.assertEqual(
            publish_db_receipt.validate_outcome(encode(receipt), previous, self.verifier, now=self.now).status,
            "DEPLOYED",
        )
        wrong_artifact = dict(receipt, artifact_key="sql:" + "a" * 64)
        with self.assertRaisesRegex(InvalidRelease, "must match"):
            publish_db_receipt.validate_outcome(encode(wrong_artifact), previous, self.verifier, now=self.now)
        receipt["status"] = "FAILED"
        with self.assertRaisesRegex(InvalidRelease, "successful receipt"):
            v23_documents.manifest_bytes(self.source, previous, encode(receipt), self.verifier)


if __name__ == "__main__":
    unittest.main()
