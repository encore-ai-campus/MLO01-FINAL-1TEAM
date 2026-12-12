from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from . import publish_teamdev_v22 as publisher
from .contract import InvalidRelease, read_manifest


class MigrationCheckTests(TestCase):
    def setUp(self):
        self.sha = "a" * 40
        self.dev = {"commit": {"sha": self.sha}, "protected": True}
        self.ci, self.ci_jobs = self.fixture("database-ci.yml", publisher.CI_JOB, 101)
        self.cd, self.cd_jobs = self.fixture("database-cd.yml", publisher.REVALIDATION_JOB, 102)
        self.clock = self.enterContext(patch.object(publisher, "time"))
        self.clock.monotonic.return_value = 0
        self.log = self.enterContext(patch("builtins.print"))
        self.api = self.enterContext(patch.object(publisher, "github"))

    def fixture(self, workflow, name, run_id):
        common = dict(head_sha=self.sha, head_branch="dev", status="completed", conclusion="success",
                      run_attempt=2)
        repo = {"full_name": publisher.REPO}
        run = dict(common, id=run_id, event="push", path=f".github/workflows/{workflow}",
                   repository=repo, head_repository=repo)
        job = dict(common, name=name, run_id=run_id)
        return {"total_count": 1, "workflow_runs": [run]}, {"total_count": 1, "jobs": [job]}

    def test_transient_absence_and_active_jobs_then_exact_attempt_success(self):
        active = dict(self.cd["workflow_runs"][0], status="in_progress", conclusion=None)
        self.api.side_effect = [
            {"total_count": 0, "workflow_runs": []}, self.cd, self.cd_jobs, self.dev,
            self.ci, self.ci_jobs, {"total_count": 1, "workflow_runs": [active]},
            {"total_count": 0, "jobs": []}, self.dev,
            self.ci, self.ci_jobs, self.cd, self.cd_jobs,
        ]
        publisher.wait_for_migration_checks(self.sha)
        self.assertEqual(self.clock.sleep.call_count, 2)
        self.assertIn("push not visible", self.log.call_args_list[0].args[0])
        self.assertIn("run 102 attempt 2", self.log.call_args_list[1].args[0])
        self.assertEqual(self.api.call_args.args[0], "actions/runs/102/attempts/2/jobs?per_page=100")
        for call in self.api.call_args_list:
            if call.args[0].startswith("actions/workflows/"):
                self.assertIn(f"branch=dev&event=push&head_sha={self.sha}&", call.args[0])

    def test_terminal_cd_job_stops_even_when_ci_is_active(self):
        self.ci["workflow_runs"][0].update(status="queued", conclusion=None)
        for result in ("skipped", "failure", "cancelled", "timed_out", "neutral", None):
            with self.subTest(result=result):
                self.cd_jobs["jobs"][0]["conclusion"] = result
                self.api.side_effect = [self.ci, {"total_count": 0, "jobs": []}, self.cd, self.cd_jobs]
                with self.assertRaisesRegex(InvalidRelease, publisher.REVALIDATION_JOB):
                    publisher.wait_for_migration_checks(self.sha)
        self.clock.sleep.assert_not_called()

    def test_no_fallback_to_old_success_or_malformed_status(self):
        run = self.ci["workflow_runs"][0]
        for change in (
            {"head_sha": "b" * 40}, {"head_branch": "main"}, {"event": "pull_request"},
            {"head_repository": None}, {"repository": {"full_name": "other/repo"}},
            {"path": ".github/workflows/other.yml"}, {"id": 0}, {"run_attempt": True},
            {"conclusion": "failure"}, {"status": "unknown", "conclusion": None},
        ):
            with self.subTest(change=change), self.assertRaises(InvalidRelease):
                self.api.side_effect = [{"total_count": 1, "workflow_runs": [dict(run, **change)]}]
                publisher.wait_for_migration_checks(self.sha)
        for response in (None, {}, {"total_count": 2, "workflow_runs": [run]},
                         {"total_count": 2, "workflow_runs": [dict(run, conclusion="failure"), run]}):
            with self.subTest(response=response), self.assertRaises(InvalidRelease):
                self.api.side_effect = [response]
                publisher.wait_for_migration_checks(self.sha)
        self.clock.sleep.assert_not_called()

    def test_reject_missing_duplicate_or_mismatched_gate_on_completed_run(self):
        job = self.ci_jobs["jobs"][0]
        for jobs in ([], [{}], [job, job], [dict(job, name="alternative")], [dict(job, run_id=102)],
                     [dict(job, run_attempt=1)], [dict(job, head_branch="main")],
                     [dict(job, head_sha="b" * 40)], [dict(job, status="in_progress", conclusion=None)]):
            with self.subTest(jobs=jobs), self.assertRaises(InvalidRelease):
                self.api.side_effect = [self.ci, {"total_count": len(jobs), "jobs": jobs}]
                publisher.wait_for_migration_checks(self.sha)
        self.clock.sleep.assert_not_called()

    def test_retry_refreshes_both_checks_and_rejects_a_new_failed_attempt(self):
        rerun = dict(self.ci["workflow_runs"][0], run_attempt=3, conclusion="failure")
        self.api.side_effect = [self.ci, self.ci_jobs, {"total_count": 0, "workflow_runs": []},
                                self.dev, {"total_count": 1, "workflow_runs": [rerun]}]
        with self.assertRaisesRegex(InvalidRelease, "attempt 3.*failure"):
            publisher.wait_for_migration_checks(self.sha)
        self.clock.sleep.assert_called_once()

    def test_stop_if_dev_moves_during_polling(self):
        self.api.side_effect = [self.ci, self.ci_jobs, {"total_count": 0, "workflow_runs": []},
                                dict(self.dev, commit={"sha": "b" * 40})]
        with self.assertRaisesRegex(InvalidRelease, "current protected dev"):
            publisher.wait_for_migration_checks(self.sha)
        self.clock.sleep.assert_called_once()

    def test_visibility_and_active_checks_have_separate_deadlines(self):
        self.ci["workflow_runs"][0].update(status="in_progress", conclusion=None)
        self.ci_jobs["jobs"][0].update(status="queued", conclusion=None)
        for limit, replies in ((60, [{"total_count": 0, "workflow_runs": []}]), (900, [self.ci, self.ci_jobs])):
            with self.subTest(limit=limit):
                self.api.side_effect = [*replies, self.cd, self.cd_jobs]
                self.clock.monotonic.side_effect = [0, limit - 2, limit]
                with self.assertRaisesRegex(InvalidRelease, f"timed out.*after {limit}s"):
                    publisher.wait_for_migration_checks(self.sha)
                self.clock.sleep.assert_called_once_with(2)
                self.clock.sleep.reset_mock()

    def test_preflight_signature_failures_are_terminal_for_both_publishers(self):
        from . import publish_teamdev_v23 as successor

        with TemporaryDirectory() as directory:
            evidence = Path(directory) / "evidence.json"
            output = Path(directory) / "approval.json"
            evidence.write_bytes(b"{}")
            for module, verify, extra in ((publisher, "verify_revalidation", []),
                                          (successor, "ReviewedTeamdevV23Increment", ["19"])):
                with (
                    self.subTest(module=module),
                    patch.dict("os.environ", {"GITHUB_SHA": self.sha, "GITHUB_RUN_ID": "42"}),
                    patch("sys.argv", ["publish", "preflight", str(evidence), str(output), *extra]),
                    patch.object(module, "require_release_run", return_value={
                        "path": ".github/workflows/release-approval.yml", "event": "workflow_dispatch",
                    }),
                    patch.object(module, "require_current_dev"),
                    patch.object(module, "reviewer_policy"),
                    patch.object(successor, "download_document"),
                    patch.object(successor, "manifest_bytes"),
                    patch.object(module, verify, side_effect=InvalidRelease("bad attestation")) as check,
                ):
                    with self.assertRaisesRegex(InvalidRelease, "bad attestation"):
                        module.main()
                    check.assert_called_once()
                    self.assertFalse(output.exists())
        self.clock.sleep.assert_not_called()


class PublisherTests(TestCase):
    def setUp(self):
        self.sha = "a" * 40
        self.now = datetime(2026, 12, 10, tzinfo=timezone.utc)
        self.run = {"id": 42, "actor": {"id": 1}, "triggering_actor": {"id": 2}}
        self.rules = {"name": publisher.ENVIRONMENT, "id": 3, "can_admins_bypass": False,
                      "deployment_branch_policy": {"protected_branches": False, "custom_branch_policies": True},
                      "protection_rules": [{"type": "required_reviewers", "prevent_self_review": True,
                                            "reviewers": [{"type": "User", "reviewer": {"id": 4}}]}]}
        self.branches = {"total_count": 1, "branch_policies": [{"type": "branch", "name": "dev"}]}
        self.review = {"state": "approved", "environments": [{"id": 3}], "user": {"id": 4}}

    def test_authorize_distinct_configured_reviewer(self):
        with patch.object(publisher, "github", side_effect=[self.rules, self.branches, [self.review]]):
            publisher.require_review(self.run)

    def test_reject_wrong_environment_actor_and_missing_approval(self):
        for reviews in ([], [dict(self.review, state="rejected")],
                        [dict(self.review, environments=[{"id": 7}])],
                        [dict(self.review, user={"id": 8})], [self.review, self.review]):
            with self.subTest(reviews=reviews), patch.object(
                publisher, "github", side_effect=[self.rules, self.branches, reviews]
            ), self.assertRaises(InvalidRelease):
                publisher.require_review(self.run)
        with patch.object(publisher, "github", side_effect=[self.rules, self.branches, [self.review]]):
            with self.assertRaises(InvalidRelease):
                publisher.require_review(dict(self.run, triggering_actor={"id": 4}))

    def test_reject_bypass_or_wildcard_branch(self):
        for rules, branches in (
            (dict(self.rules, can_admins_bypass=True), self.branches),
            (self.rules, {"total_count": 1, "branch_policies": [{"type": "branch", "name": "*"}]}),
        ):
            with patch.object(publisher, "github", side_effect=[rules, branches]), self.assertRaises(InvalidRelease):
                publisher.reviewer_policy()

    def test_authorization_entry_point_requires_review_before_writing(self):
        from .contract import GitHubAttestations
        from release_policy import BASELINE_SHA, REVIEWED_SHA, TEAM_DATABASE, TEAM_V23

        run = dict(self.run, path=".github/workflows/release-approval.yml")
        with TemporaryDirectory() as directory:
            evidence = Path(directory) / "evidence.json"
            output = Path(directory) / "authorization.json"
            evidence.write_bytes(publisher.encode({
                "schema_version": 1, "target": TEAM_DATABASE, "source_sha": self.sha,
                "migration_sha": REVIEWED_SHA, "baseline_sha": BASELINE_SHA,
                "migrations": [{"version": v, "path": p, "sha256": d} for v, p, d in TEAM_V23],
            }))
            with (
                patch.dict("os.environ", {"GITHUB_SHA": self.sha, "GITHUB_RUN_ID": "42"}),
                patch("sys.argv", ["publish", "authorization", str(evidence), str(output)]),
                patch.object(publisher, "require_release_run", return_value=run),
                patch.object(publisher, "require_current_dev") as current_dev,
                patch.object(publisher, "require_migration_checks") as checks,
                patch.object(GitHubAttestations, "verify"),
                patch.object(publisher, "github", side_effect=[
                    self.rules, self.branches, [], self.rules, self.branches, [self.review],
                ]),
            ):
                with self.assertRaises(InvalidRelease):
                    publisher.main()
                self.assertFalse(output.exists())
                publisher.main()
                self.assertEqual(current_dev.call_count, 3)
                checks.assert_called_once_with(self.sha)
            self.assertIn(b'"decision":"deploy"', output.read_bytes())

    def test_verify_exact_v22_manifest_and_independent_signed_approval(self):
        from .contract import GitHubAttestations
        from release_policy import BASELINE_SHA, REVIEWED_SHA, TEAM_DATABASE, TEAM_V22, TEAM_V23

        raw = publisher.manifest_bytes(self.sha)
        evidence = publisher.encode({
            "schema_version": 1, "target": TEAM_DATABASE, "source_sha": self.sha,
            "migration_sha": REVIEWED_SHA, "baseline_sha": BASELINE_SHA,
            "migrations": [{"version": v, "path": p, "sha256": d} for v, p, d in TEAM_V23],
        })
        with patch.object(GitHubAttestations, "verify") as verify:
            manifest = read_manifest(raw, GitHubAttestations())
            self.assertEqual(manifest.target("DB01").artifact.entries, TEAM_V22)
            approval = publisher.authorization_bytes(manifest, self.now)
            publisher.verified_documents(raw, evidence, approval, self.sha, now=self.now)
            verify.assert_called_with(approval, "authorization", source_sha=self.sha)
            for document in (
                approval.replace(manifest.digest.encode(), b"0" * 64),
                approval.replace(b'"deploy"', b'"hold"'),
                approval.replace(b'"independent"', b'"protected-dev"'),
            ):
                with self.assertRaises(InvalidRelease):
                    publisher.verified_documents(raw, evidence, document, self.sha, now=self.now)
            with self.assertRaises(InvalidRelease):
                publisher.verified_documents(raw, evidence, approval, "b" * 40, now=self.now)
