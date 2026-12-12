from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from . import publish_teamdev_v22 as publisher
from .contract import InvalidRelease, read_manifest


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
