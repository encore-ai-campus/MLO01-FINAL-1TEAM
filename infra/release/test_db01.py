"""Exercise the signed successor's selection and preservation boundaries."""

import base64
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from . import db01, db_revision, publish_db01
from .contract import InvalidRelease, read_manifest
from .publish_teamdev_v22 import ChecksPending, encode
import migrate_v21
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

    def release(self, batch=None, *, signer=None):
        selected = self.batch if batch is None else batch
        manifest = read_manifest(db01.manifest_bytes(self.source, "rag-v2.4", self.previous, selected), self.verifier)
        return db01.ReviewedDB01Release(manifest, self.previous, self.repo, Mock(),
                                        signer=self.source if signer is None else signer)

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
            checks.assert_called_once_with(self.source, repository=self.repo, signer=self.source)
        release.journal.start.assert_not_called()
        with patch.object(db01, "require_checks") as checks:
            release.reserve()
            checks.assert_called_once_with(self.source, repository=self.repo, signer=self.source)
        release.journal.start.assert_called_once()

    def test_reservation_rechecks_all_three_distinct_revisions(self):
        signer, tip = "a" * 40, "b" * 40
        release = self.release(signer=signer)
        with (
            patch.object(db01, "github", return_value={"protected": True, "commit": {"sha": tip}}),
            patch.object(db01, "protected_history", return_value=(tip, self.source)),
            patch.object(db01, "require_current_dev"),
            patch.object(db01, "require_migration_checks") as checks,
        ):
            release.reserve()
            self.assertCountEqual([c.args[0] for c in checks.call_args_list], [self.source, signer, tip])
            checks.assert_any_call(signer, cd_job="Check trusted dev migration changes", dev_sha=tip)
            checks.assert_any_call(self.source, cd_job=db01.MIGRATION_CD_JOB, dev_sha=tip)
            release.journal.start.assert_called_once()

    def test_signer_ci_rechecked_after_restore_before_reservation_and_sql(self):
        signer, tip = "a" * 40, "b" * 40
        for error in (InvalidRelease("signer CI failed"), ChecksPending(["signer CI active"], missing=False)):
            release = self.release(signer=signer)
            with (
                self.subTest(error=error),
                patch.object(db01, "github", return_value={"protected": True, "commit": {"sha": tip}}),
                patch.object(db01, "protected_history", return_value=(tip, self.source)) as history,
                patch.object(db01, "require_current_dev"),
                patch.object(db01, "require_migration_checks") as checks,
                patch.object(migrate_v21, "verify_identity"),
                patch.object(migrate_v21, "psql", return_value=encode(db01.history_for(self.prefix))),
                patch.object(migrate_v21, "run", return_value=b"image"),
                patch.object(migrate_v21, "offline_restore", return_value=("layout", "fingerprint")) as restore,
                patch.object(migrate_v21, "apply_batch") as apply_sql,
                patch("os.umask"),
                patch("builtins.print"),
            ):
                def check(revision, **kwargs):
                    if restore.called and revision == signer:
                        raise error

                checks.side_effect = check
                self.assertEqual(db01.require_checks(self.source, repository=self.repo, signer=signer), tip)
                self.assertCountEqual([c.args[0] for c in checks.call_args_list], [self.source, signer, tip])
                with self.assertRaisesRegex(type(error), "signer CI"):
                    migrate_v21.apply("fixture", db01.DATABASE, self.repo, {**self.prefix, **self.batch},
                                      self.source, service_checks=Mock(), identity=Mock(), reviewed_release=release)
                restore.assert_called_once()
                history.assert_called_with(self.repo, {"protected": True, "commit": {"sha": tip}}, self.source, signer)
                release.journal.start.assert_not_called()
                apply_sql.assert_not_called()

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


class RevisionTests(unittest.TestCase):
    def setUp(self):
        self.repo = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.git("init", "-q", "-b", "dev")
        self.git("config", "user.name", "CI")
        self.git("config", "user.email", "ci@example.invalid")
        self.sql = "infra/database/migrations/v2.1/test.sql"
        self.source = self.commit(self.sql)
        self.discord = ".github/workflows/discord-notify.yml"

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.repo), *args], text=True).strip()

    def commit(self, *paths):
        for name in paths:
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a") as output:
                output.write("revision\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "fixture")
        return self.git("rev-parse", "HEAD")

    def test_discord_then_docs_allow_distinct_signed_revisions(self):
        signer = self.commit(self.discord)
        tip = self.commit("README.md", "docs/cicd/discord-channels.md")
        self.assertEqual(db_revision.evidence_base(self.repo, tip, self.source, signer), self.source)
        with self.assertRaises(InvalidRelease):
            db_revision.evidence_base(self.repo, tip, signer, self.source)

    def cd_scope(self, before, tip):
        # Execute the same module and output protocol as Database CD.
        return subprocess.check_output(
            [sys.executable, "-B", "-P", "-m", "infra.release.db_revision", before, tip],
            cwd=self.repo, env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[2])},
            text=True,
        ).strip()

    def test_guide_merge_after_policy_change_reuses_the_rehearsed_base(self):
        self.git("switch", "-qc", "guide")
        self.commit("README.md", "doc/ci.md", "doc/database.md", "doc/nested/guide.md", "docs/cicd/README.md")
        self.git("switch", "-q", "dev")
        base = self.commit("infra/release/db_revision.py", ".github/workflows/database-cd.yml")
        self.assertEqual(self.cd_scope(self.source, base), "rehearsal=true")
        self.git("merge", "--no-ff", "-qm", "guide", "guide")
        tip = self.git("rev-parse", "HEAD")
        self.assertEqual(self.cd_scope(base, tip), "rehearsal=false")
        self.assertEqual(db_revision.evidence_base(self.repo, tip, base), base)

    def test_out_of_scope_and_mixed_changes_require_a_new_rehearsal(self):
        before = self.source
        for paths in (("apps/example.py",), ("doc/guide.md", self.discord, "docs/setup.sh"),
                      ("doc/notes.md", self.sql), ("other/README.md",)):
            with self.subTest(paths=paths):
                tip = self.commit(*paths)
                self.assertEqual(self.cd_scope(before, tip), "rehearsal=true")
                self.assertEqual(db_revision.evidence_base(self.repo, tip), tip)
                with self.assertRaises(InvalidRelease):
                    db_revision.evidence_base(self.repo, tip, before)
                before = tip

    def test_push_with_intermediate_change_and_revert_still_rehearses(self):
        changed = self.commit(self.sql)
        self.git("revert", "--no-edit", changed)
        tip = self.git("rev-parse", "HEAD")
        self.assertEqual(self.git("diff", "--name-only", self.source, tip), "")
        self.assertEqual(self.cd_scope(self.source, tip), "rehearsal=true")
        self.assertEqual(db_revision.evidence_base(self.repo, tip), tip)

    def test_first_parent_merge_excludes_topic_as_approval_source(self):
        self.git("switch", "-qc", "topic")
        topic = self.commit(self.discord)
        self.git("switch", "-q", "dev")
        self.git("merge", "--no-ff", "-qm", "reviewed", "topic")
        tip = self.git("rev-parse", "HEAD")
        self.assertEqual(db_revision.evidence_base(self.repo, tip, self.source), self.source)
        with self.assertRaises(InvalidRelease):
            db_revision.evidence_base(self.repo, tip, topic)

    def test_mixed_input_and_revert_do_not_restore_old_eligibility(self):
        for path in (self.sql, "infra/database/migrations/v2.1/README.md", "infra/release/contract.py",
                     ".github/workflows/release-approval.yml", ".github/workflows/discord-other.yml",
                     "infra/database/apply-db-release.py", ".gitattributes", "requirements.txt"):
            with self.subTest(path=path):
                self.git("reset", "-q", "--hard", self.source)
                changed = self.commit(self.discord, path)
                with self.assertRaises(InvalidRelease):
                    db_revision.evidence_base(self.repo, changed, self.source)
                self.git("revert", "--no-edit", changed)
                with self.assertRaises(InvalidRelease):
                    db_revision.evidence_base(self.repo, self.git("rev-parse", "HEAD"), self.source)

    def test_rename_out_of_db_or_symlink_is_not_documentation(self):
        self.git("mv", self.sql, "README.md")
        with self.assertRaises(InvalidRelease):
            db_revision.evidence_base(self.repo, self.commit(), self.source)
        self.git("reset", "-q", "--hard", self.source)
        (self.repo / "README.md").symlink_to(self.sql)
        with self.assertRaises(InvalidRelease):
            db_revision.evidence_base(self.repo, self.commit(), self.source)

    def test_unrelated_history_and_malformed_sha_are_rejected(self):
        for sha in ("dev", self.source[:7], "b" * 40, "--help", ""):
            with self.subTest(sha=sha), self.assertRaises(InvalidRelease):
                db_revision.evidence_base(self.repo, self.source, sha)

    def test_requires_tip_checks_and_original_rehearsal(self):
        tip = self.commit(self.discord)
        with (
            patch.object(db01, "github", return_value={"protected": True, "commit": {"sha": tip}}),
            patch.object(db01, "require_migration_checks") as checks,
            patch.object(db01, "require_current_dev") as current,
        ):
            db01.require_checks(self.source, repository=self.repo)
            self.assertEqual(checks.call_count, 2)
            checks.assert_any_call(tip, cd_job="Check trusted dev migration changes", dev_sha=tip)
            checks.assert_any_call(self.source, cd_job=db01.MIGRATION_CD_JOB, dev_sha=tip)
            current.assert_called_once_with(tip)
            checks.side_effect = [None, InvalidRelease("skipped")]
            with self.assertRaisesRegex(InvalidRelease, "skipped"):
                db01.require_checks(self.source, repository=self.repo)

    def test_unprotected_or_racing_dev_holds_release(self):
        branch = {"protected": False, "commit": {"sha": self.source}}
        with (
            patch.object(db01, "github", return_value=branch),
            patch.object(db01, "require_migration_checks") as checks,
            patch.object(db01, "require_current_dev", side_effect=InvalidRelease("moved")),
        ):
            with self.assertRaisesRegex(InvalidRelease, "protected"):
                db01.require_checks(self.source, repository=self.repo)
            checks.assert_not_called()
            branch["protected"] = True
            with self.assertRaisesRegex(InvalidRelease, "moved"):
                db01.require_checks(self.source, repository=self.repo)

    def test_approval_requires_compatible_signed_source_and_environment(self):
        signer = self.commit(self.discord)
        output = self.repo / "authorization.json"
        manifest = Mock(source_sha=self.source, sequence=4, digest="f" * 64)
        with (
            patch.dict("os.environ", {"GITHUB_SHA": signer, "GITHUB_RUN_ID": "12"}),
            patch("sys.argv", ["publish", "authorization", "11", "--output", str(output)]),
            patch.object(publish_db01, "require_release_run", return_value={"event": "workflow_dispatch"}),
            patch.object(publish_db01, "download_document"),
            patch.object(publish_db01, "read_manifest", return_value=manifest),
            patch.object(publish_db01, "db_target"),
            patch.object(publish_db01, "require_checks") as checks,
            patch.object(publish_db01, "require_review", side_effect=InvalidRelease("no approval")) as review,
        ):
            with self.assertRaisesRegex(InvalidRelease, "no approval"):
                publish_db01.main()
            checks.assert_called_once_with(self.source, signer=signer)
            self.assertFalse(output.exists())
            review.side_effect = None
            publish_db01.main()
            self.assertIn(manifest.digest.encode(), output.read_bytes())


if __name__ == "__main__":
    unittest.main()
