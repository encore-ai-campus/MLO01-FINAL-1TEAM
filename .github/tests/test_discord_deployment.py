import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import discord_deployment as d
sys.path.pop(0)

ADMIN = "123456789012345678"
REVIEWER = "234567890123456789"
USERS = {"gururr-lab": {"discord_id": ADMIN, "name": "관리자"},
         "rlaskaehd": {"discord_id": REVIEWER, "name": "검토자"}}
PENDING = {"environment": {"name": d.ENVIRONMENT},
           "reviewers": [{"type": "User", "reviewer": {"login": "rlaskaehd"}}]}
REVIEW = {"state": "approved", "user": {"login": "rlaskaehd"},
          "environments": [{"name": d.ENVIRONMENT}], "comment": "승인 @everyone <@123>"}
DETECTED = "2026-12-14 09:07:00 KST"


class DeploymentTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(redirect_stdout(io.StringIO()))
        self.run = {
            "id": 123, "run_number": 7, "run_attempt": 1, "event": "workflow_dispatch",
            "repository": {"full_name": d.REPO}, "head_repository": {"full_name": d.REPO},
            "head_branch": "dev", "head_sha": "a" * 40, "actor": {"login": "someone-else"},
            "name": "Approve DB01 migration execution", "path": ".github/workflows/release-approval.yml",
            "status": "completed", "conclusion": "success",
        }
        self.config = d.source(self.run)
        self.jobs = [{"name": "authorize", "conclusion": "success", "completed_at": "2026-12-31T15:00:00Z"}]
        self.approvals = [REVIEW]
        self.pending = [PENDING]
        self.artifacts = []
        self.posts = []
        self.routes = []
        self.enterContext(patch.object(d, "github", side_effect=self.get))
        self.enterContext(patch.object(d, "read", side_effect=self.deliver))
        self.enterContext(patch.object(d.time, "sleep"))
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.output = self.temp / "output"
        self.enterContext(patch.dict(os.environ, {
            "GITHUB_OUTPUT": str(self.output), "DISCORD_USER_MAP": json.dumps(USERS),
            "DISCORD_WEBHOOK_URL": "https://discord.com/api/webhooks/123/mock?wait=false",
        }, clear=True))

    def get(self, path):
        self.routes.append(path)
        if path.endswith("/jobs?per_page=100"):
            return {"jobs": self.jobs}
        if path.endswith("/approvals"):
            return self.approvals
        if path.endswith("/pending_deployments"):
            return self.pending
        if path.startswith("/actions/artifacts?"):
            return {"total_count": len(self.artifacts), "artifacts": self.artifacts}
        if path == "/actions/runs/987":
            return {"path": d.OBSERVER, "event": "workflow_run", "head_branch": "main"}
        if path == "/actions/runs/123":
            return self.run
        if path.startswith("/deployments?"):
            return [{"id": 12, "environment": d.ENVIRONMENT, "ref": "dev"}]
        if path.startswith("/deployments/12/statuses"):
            return [{"state": "waiting", "created_at": t, "log_url": f"{d.WEB}/{n}/job/22"}
                    for n, t in ((999, "2025-01-01T00:00:00Z"), (123, "2026-12-14T00:07:04Z"),
                                 (123, "2026-12-14T00:07:00Z"))]
        self.fail(f"unexpected route {path}")

    def deliver(self, request):
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.full_url, "https://discord.com/api/webhooks/123/mock?wait=true")
        message = json.loads(request.data)
        self.posts.append(message)
        return {"id": ADMIN, "mentions": [{"id": uid} for uid in message["allowed_mentions"]["users"]]}

    def finish(self):
        return d.events(self.run, self.config, "completed")

    def message(self, event):
        return d.payload(self.run, self.config, dict(event, detected=DETECTED), USERS)

    def test_sources_reject_forks_dispatch_on_wrong_branch_and_untrusted_workflows(self):
        for change in ({"head_branch": "main"}, {"head_repository": None},
                       {"repository": {"full_name": "fork/repo"}}, {"event": "pull_request"},
                       {"path": ".github/workflows/other.yml"}, {"run_attempt": 2}):
            self.assertIsNone(d.source(dict(self.run, **change)))
        for name, cfg in d.SOURCES.items():
            run = dict(self.run, path=".github/workflows/" + name, head_branch=cfg.branch, event=cfg.triggers[0])
            self.assertEqual(d.source(run), cfg)

    def test_pending_once_despite_repeated_waiting_states_and_same_sha(self):
        d.inspect(self.run, self.config, "requested", self.temp)
        d.send(self.run, self.config, self.temp)
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(self.posts[0]["allowed_mentions"], {"parse": [], "users": [REVIEWER]})
        self.assertEqual(self.posts[0]["embeds"][0]["fields"][:2], [
            {"name": "이벤트", "value": "배포 승인 요청", "inline": True},
            {"name": "발생 일시", "value": DETECTED, "inline": True},
        ])

    def test_stale_request_and_wrong_environment_do_not_ping(self):
        d.inspect(self.run, self.config, "requested", self.temp)
        self.pending = [{"environment": {"name": "unrelated"}}]
        d.send(self.run, self.config, self.temp)
        self.assertFalse(self.posts)
        self.assertEqual(d.events(self.run, self.config, "requested"), [])

    def test_approval_mentions_only_admin_and_preserves_comment_and_link(self):
        approved, result = self.finish()
        message = self.message(approved)
        self.assertEqual(message["allowed_mentions"], {"parse": [], "users": [ADMIN]})
        self.assertIn(f"<@{ADMIN}>", message["content"])
        self.assertNotIn("KST", message["content"])
        embed = message["embeds"][0]
        self.assertEqual(embed["url"], f"{d.WEB}/123")
        self.assertEqual(embed["title"], "#7 | " + self.run["name"])
        fields = embed["fields"]
        self.assertEqual(fields[0]["value"], "배포 승인 완료")
        self.assertEqual(fields[1], {"name": "감지 시각", "value": DETECTED, "inline": True})
        self.assertIn("rlaskaehd", fields[3]["value"])
        self.assertEqual(fields[-1]["value"], REVIEW["comment"])
        self.assertEqual(self.message(result)["allowed_mentions"]["users"], [])
        self.assertEqual(self.message(result)["embeds"][0]["fields"][1]["value"], "2027-01-01 00:00:00 KST")

    def test_rejection_is_not_a_second_deployment_failure(self):
        self.approvals = [dict(REVIEW, state="rejected", user={"login": "other"})]
        self.run["conclusion"] = "failure"
        events = self.finish()
        self.assertEqual([e["kind"] for e in events], ["rejected"])
        self.assertEqual(self.message(events[0])["embeds"][0]["fields"][3]["value"], "other")

    def test_cancelled_without_review_is_not_rejection(self):
        self.approvals = [dict(REVIEW, environments=[{"name": "unrelated"}])]
        self.run["conclusion"] = "cancelled"
        self.assertEqual(self.finish(), [])

    def test_approved_then_failed_and_no_spurious_admin_mention(self):
        self.approvals = [dict(REVIEW, user={"login": "other"})]
        self.run["conclusion"] = self.jobs[0]["conclusion"] = "failure"
        events = self.finish()
        self.assertEqual([e["kind"] for e in events], ["approved", "failure"])
        self.assertEqual(self.message(events[0])["allowed_mentions"]["users"], [])

    def test_skipped_job_and_noop_database_cd(self):
        self.jobs[0]["conclusion"] = "skipped"
        self.approvals = []
        self.assertFalse(self.finish())
        self.config = d.SOURCES["database-cd.yml"]
        self.jobs = [{"name": "Check trusted dev migration changes", "conclusion": "success"}]
        self.assertFalse(self.finish())

    def test_monitoring_status_and_preflight(self):
        self.config = d.SOURCES["monitoring-cd.yml"]
        self.jobs[0]["name"] = "MON01 실제 배포"
        for state, label in (("success", "배포 성공"), ("failure", "배포 실패")):
            self.run["conclusion"] = self.jobs[0]["conclusion"] = state
            self.assertEqual(self.message(self.finish()[0])["embeds"][0]["fields"][0]["value"], label)
        self.jobs[0]["name"] = "validate"
        self.assertTrue(self.finish()[0]["preflight"])
        self.assertFalse(any(url.endswith("/approvals") for url in self.routes))

    def test_timestamp_boundaries_and_fallback(self):
        for ts in (None, "wrong", "2026-12-14T00:00:00", 55):
            self.assertEqual(d.when(ts, DETECTED), ("감지 시각", DETECTED))
        self.assertEqual(d.when("2026-12-13T19:07:00-05:00", DETECTED), ("발생 일시", DETECTED))
        self.assertEqual(d.when("2026-12-13T14:59:59Z", DETECTED)[1], "2026-12-13 23:59:59 KST")

    def test_duplicate_delivery_and_claim_content(self):
        d.inspect(self.run, self.config, "completed", self.temp)
        claim = (self.temp / "discord-claim.txt").read_text()
        self.assertEqual(claim, "discord-deploy-123-1-completed")
        self.artifacts.append({"name": claim, "expired": False, "workflow_run": {"id": 987}})
        d.inspect(self.run, self.config, "completed", self.temp)
        self.assertEqual(self.output.read_text().splitlines(), ["claim=" + claim])
        self.assertNotEqual(claim, d.claim_name(self.run, "requested"))
        self.assertNotEqual(claim, d.claim_name(dict(self.run, run_attempt=2), "completed"))

    def test_uncertain_delivery_no_retry_or_secret_in_logs(self):
        d.inspect(self.run, self.config, "completed", self.temp)
        log = io.StringIO()
        with patch.object(d, "read", side_effect=TimeoutError("sensitive")) as read, redirect_stdout(log):
            with self.assertRaises(RuntimeError):
                d.send(self.run, self.config, self.temp)
        self.assertEqual(read.call_count, 2)  # one approval, one result
        self.assertNotIn("sensitive", log.getvalue())
        self.assertNotIn(REVIEW["comment"], log.getvalue())

    def test_no_missing_or_broad_mentions_and_no_redirect(self):
        approved = dict(self.finish()[0], detected=DETECTED)
        with self.assertRaises(RuntimeError):
            d.payload(self.run, self.config, approved, {})
        with patch.object(d, "read", return_value={"id": ADMIN, "mentions": []}):
            with self.assertRaises(RuntimeError):
                d.post(self.message(approved))
        self.assertIsNone(d.NoRedirect().redirect_request())
        os.environ["DISCORD_WEBHOOK_URL"] = "https://example.org/api/webhooks/123/mock"
        with self.assertRaises(RuntimeError):
            d.post(self.message(approved))

    def test_workflow_isolation(self):
        source = (ROOT / "workflows/discord-deployment.yml").read_text(encoding="utf-8")
        self.assertIn("ref: $" + "{{ github.sha }}", source)
        self.assertIn("actions: read", source)
        self.assertIn("deployments: read", source)
        self.assertIn("persist-credentials: false", source)
        self.assertIn("github.run_attempt == 1", source)
        self.assertNotIn("environment:", source)
        self.assertNotIn(": write", source)
        self.assertNotIn("head_sha", source)
        self.assertNotIn("self-hosted", source)
        self.assertLess(source.index("actions/upload-artifact@"), source.index("DISCORD_WEBHOOK_URL:"))

    def test_observer_handles_delayed_preflight_and_stops_at_gate(self):
        self.run["status"] = "in_progress"
        self.approvals.clear()
        with patch.object(d, "current_pending", side_effect=[None, PENDING]):
            self.assertEqual(d.wait_for_review(123), PENDING)
        d.time.sleep.assert_called_once_with(15)
        with patch.object(d.time, "monotonic", side_effect=[0, 1400]):
            with self.assertRaises(RuntimeError):
                d.wait_for_review(123)

    def test_ignore_unrelated_or_ambiguous_decisions(self):
        self.approvals = [dict(REVIEW, environments=[{"name": "other"}])]
        with self.assertRaises(RuntimeError):
            self.finish()
        self.approvals = [REVIEW, dict(REVIEW, state="rejected")]
        with self.assertRaises(RuntimeError):
            self.finish()

    def test_wrong_workflow_cannot_suppress_notification(self):
        key = d.claim_name(self.run, "completed")
        artifact = {"name": key, "expired": False, "workflow_run": {"id": 987}}
        with patch.object(d, "github", side_effect=[
            {"artifacts": [artifact], "total_count": 1},
            {"path": ".github/workflows/other.yml", "event": "workflow_run", "head_branch": "main"},
        ]):
            self.assertFalse(d.already_claimed(key))

    def test_failed_post_does_not_swallow_result_and_preserves_thread(self):
        os.environ["DISCORD_WEBHOOK_URL"] += "&thread_id=123"
        d.inspect(self.run, self.config, "completed", self.temp)
        with patch.object(d, "read", side_effect=[TimeoutError(), {"id": ADMIN}]) as read:
            with self.assertRaises(RuntimeError):
                d.send(self.run, self.config, self.temp)
        self.assertEqual(read.call_count, 2)
        self.assertTrue(read.call_args.args[0].full_url.endswith("?thread_id=123&wait=true"))

    def test_approval_time_and_long_comment(self):
        self.approvals = [dict(REVIEW, submitted_at="2026-12-13T15:00:00Z", comment="가" * 1025)]
        fields = self.message(self.finish()[0])["embeds"][0]["fields"]
        self.assertEqual(fields[1]["value"], "2026-12-14 00:00:00 KST")
        self.assertLessEqual(len(fields[-1]["value"]), 1000)
        self.assertIn("Actions", fields[-1]["value"])

    def test_observed_workflow_names_and_gates(self):
        workflows = ROOT / "workflows"
        observer = (workflows / "discord-deployment.yml").read_text(encoding="utf-8")
        for path, config in d.SOURCES.items():
            with self.subTest(workflow=path):
                source = (workflows / path).read_text(encoding="utf-8")
                name = next(line[5:].strip() for line in source.splitlines() if line.startswith("name:"))
                self.assertIn("      - " + name, observer.splitlines())
                for job in config.jobs:
                    self.assertTrue(any(line in ("  " + job + ":", "    name: " + job)
                                        for line in source.splitlines()), job)
                if config.protected:
                    self.assertIn("    environment: " + d.ENVIRONMENT, source.splitlines())
