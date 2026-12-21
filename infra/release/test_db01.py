"""Exercise the signed successor's selection and preservation boundaries."""

import base64
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from . import db01, db_revision, publish_db01, publish_teamdev_v22 as publisher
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
                history.assert_called_with(self.repo, {"protected": True, "commit": {"sha": tip}},
                                           self.source, signer, select_push=db01.first_dev_push)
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

    def push_api(self, tip, pushes):
        """Mock only the GitHub transport, including the latest-attempt rechecks."""
        branch = {"protected": True, "commit": {"sha": tip}}
        repo = {"full_name": publisher.REPO}
        responses = {"branches/dev": branch}
        for number, (sha, rehearsal) in enumerate(pushes.items(), 1):
            for offset, workflow in enumerate(("database-ci.yml", "database-cd.yml")):
                run_id = 2 * number + offset
                fields = dict(head_sha=sha, head_branch="dev", run_attempt=1,
                              status="completed", conclusion="success")
                run = dict(fields, id=run_id, event="push", repository=repo, head_repository=repo,
                           path=f".github/workflows/{workflow}")
                jobs = [dict(fields, name=publisher.CI_JOB, run_id=run_id)]
                if workflow == "database-cd.yml":
                    jobs = [dict(fields, name="Check trusted dev migration changes", run_id=run_id),
                            dict(fields, name=publisher.MIGRATION_CD_JOB, run_id=run_id)]
                    if rehearsal == "in_progress":
                        for item in (run, jobs[-1]):
                            item.update(status="in_progress", conclusion=None)
                    else:
                        jobs[-1]["conclusion"] = rehearsal
                responses[f"actions/workflows/{workflow}/runs?branch=dev&event=push&head_sha={sha}&per_page=10"] = {
                    "total_count": 1, "workflow_runs": [run],
                }
                responses[f"actions/runs/{run_id}/attempts/1/jobs?per_page=100"] = {
                    "total_count": len(jobs), "jobs": jobs,
                }
                responses[f"actions/runs/{run_id}"] = run

        def read(path, **kwargs):
            if path.startswith("actions/workflows/") and path not in responses:
                return {"total_count": 0, "workflow_runs": []}
            return responses[path]

        return read

    def test_manifest_after_db_and_docs_in_one_push(self):
        db = self.commit(self.sql)
        self.commit("doc/guide.md")
        tip = self.commit("docs/guide.md")
        self.assertEqual(self.cd_scope(self.source, tip), "rehearsal=true")
        self.assertEqual(db_revision.evidence_base(self.repo, tip), db)
        output = self.repo / "manifest.json"
        api = self.push_api(tip, {tip: "success"})
        with (
            patch.object(db01, "github", side_effect=api),
            patch.object(publisher, "github", side_effect=api),
            patch.object(Path, "cwd", return_value=self.repo),
            patch.dict(os.environ, {"GITHUB_SHA": tip, "GITHUB_RUN_ID": "10"}),
            patch("sys.argv", ["publish", "manifest", "rag-v2.4", "8", "previous", "9", str(output)]),
            patch.object(publish_db01, "require_release_run", return_value={"event": "workflow_dispatch"}),
            patch.object(publish_db01, "download_document"),
            patch.object(publish_db01, "deployed_predecessor"),
            patch.object(publish_db01, "reviewed_batch", return_value=({}, {}, b"")),
            patch.object(publish_db01, "manifest_bytes", return_value=b"checked"),
        ):
            publish_db01.main()
            self.assertEqual(output.read_bytes(), b"checked")

    def test_rebased_push_followed_by_independent_pushes_keeps_its_rehearsal(self):
        self.commit(self.sql)
        pushed = self.commit("doc/guide.md")
        manifest = self.commit(self.discord)
        signer = self.commit("README.md")
        tip = self.commit("docs/extra.md")
        for status in ("success", "skipped", "failure", "in_progress"):
            api = self.push_api(tip, {pushed: status, manifest: "skipped", signer: "skipped", tip: "skipped"})
            with (self.subTest(status=status), patch.object(db01, "github", side_effect=api),
                  patch.object(publisher, "github", side_effect=api)):
                if status == "success":
                    self.assertEqual(db01.require_checks(manifest, repository=self.repo, signer=signer), tip)
                else:
                    with self.assertRaises(ChecksPending if status == "in_progress" else InvalidRelease):
                        db01.require_checks(manifest, repository=self.repo, signer=signer)

    def test_later_success_cannot_mask_failed_or_partial_original_push(self):
        db = self.commit(self.sql)
        tip = self.commit("docs/guide.md")
        for problem in ("failure", "in_progress", "missing_cd", "missing_ci", "truncated", "duplicate"):
            api = self.push_api(tip, {db: problem, tip: "success"})

            def read(path, **kwargs):
                if db in path and "database-ci.yml" in path and problem == "missing_ci":
                    return {"total_count": 0, "workflow_runs": []}
                if db in path and "database-cd.yml" in path:
                    if problem in ("missing_cd", "truncated"):
                        return {"total_count": int(problem == "truncated"), "workflow_runs": []}
                    if problem == "duplicate":
                        return {"total_count": 2, "workflow_runs": api(path)["workflow_runs"] * 2}
                return api(path)

            with (self.subTest(problem=problem), patch.object(db01, "github", side_effect=read),
                  patch.object(publisher, "github", side_effect=read), self.assertRaises(InvalidRelease)):
                db01.require_checks(tip, repository=self.repo)

    def test_no_rehearsal_after_manifest_or_before_changed_inputs_is_reused(self):
        self.commit(self.sql)
        manifest = self.commit("docs/guide.md")
        tip = self.commit(self.discord)
        api = self.push_api(tip, {self.source: "success", manifest: "skipped", tip: "success"})
        with (patch.object(db01, "github", side_effect=api),
              patch.object(publisher, "github", side_effect=api), self.assertRaisesRegex(InvalidRelease, "skipped")):
            db01.require_checks(manifest, repository=self.repo)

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
