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
# main does not ship the DB workflows being observed on dev. Read only their YAML.
DEV_WORKFLOWS = (ROOT.parent / "dev-contract" / ".github" / "workflows"
                 if os.getenv("GITHUB_BASE_REF") == "main" else ROOT / "workflows")
sys.path.insert(0, str(ROOT / "scripts"))
import discord_deployment as d
sys.path.pop(0)
REAL_READ = d.read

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
        self.receipts = []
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
            items = [a for a in self.artifacts if f"name={a['name']}&" in path]
            return {"total_count": len(items), "artifacts": items}
        if path == "/actions/runs/987/artifacts?per_page=100":
            return {"total_count": len(self.receipts), "artifacts": self.receipts}
        if path == "/actions/runs/123/attempts/1":
            return self.run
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
        return (d.events(self.run, self.config, "decision")
                + d.events(self.run, self.config, "completed"))

    def message(self, event):
        run = dict(self.run, repository={"visibility": "public", "private": False})
        card = d.payload(run, self.config, dict(event, detected=DETECTED), USERS)
        with patch("discord_cards.VERIFIED_ARCHIVES", {(d.REPO, "test-channel")}):
            return card.render("test-channel", card.targets)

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
        self.assertEqual(self.posts[0]["allowed_mentions"], {"parse": [], "users": []})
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
        self.assertEqual(embed["url"], f"{d.WEB}/123/attempts/1")
        self.assertEqual(embed["title"], "Actions #7 | " + self.run["name"])
        fields = embed["fields"]
        self.assertEqual(fields[0]["value"], "배포 승인 완료")
        self.assertEqual(fields[1], {"name": "감지 시각", "value": DETECTED, "inline": True})
        self.assertIn("rlaskaehd", next(f["value"] for f in fields if f["name"] == "승인자"))
        self.assertEqual(fields[-2]["value"], "승인 ＠everyone [멘션]")
        self.assertEqual(self.message(result)["allowed_mentions"]["users"], [])
        self.assertEqual(self.message(result)["embeds"][0]["fields"][1]["value"], "2027-01-01 00:00:00 KST")

    def test_rejection_is_not_a_second_deployment_failure(self):
        self.approvals = [dict(REVIEW, state="rejected", user={"login": "other"})]
        self.run["conclusion"] = "failure"
        events = self.finish()
        self.assertEqual([e["kind"] for e in events], ["rejected"])
        fields = self.message(events[0])["embeds"][0]["fields"]
        self.assertEqual(next(f["value"] for f in fields if f["name"] == "검토자"), "other")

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
        for state, label in (("success", "실제 서버 배포 성공"), ("failure", "실제 서버 배포 실패")):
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
        self.artifacts.append({"name": claim, "id": 52, "expired": False, "workflow_run": {"id": 987}})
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
        self.assertEqual(read.call_count, 1)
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
        self.assertIn("discord-observe-", source)
        self.assertIn("discord-outcome-", source)
        self.assertIn("github.event.workflow_run.run_attempt > 1", source)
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
        with patch.object(d.time, "monotonic", side_effect=[0, d.WATCH_SECONDS + 1]):
            self.assertIsNone(d.wait_for_review(123))

    def test_ignore_unrelated_or_ambiguous_decisions(self):
        self.approvals = [dict(REVIEW, environments=[{"name": "other"}])]
        self.assertEqual(self.finish(), [])
        self.approvals = [REVIEW, dict(REVIEW, state="rejected")]
        with self.assertRaises(RuntimeError):
            self.finish()

    def test_wrong_workflow_cannot_suppress_notification(self):
        key = d.claim_name(self.run, "completed")
        artifact = {"name": key, "id": 52, "expired": False, "workflow_run": {"id": 987}}
        with patch.object(d, "github", side_effect=[
            {"artifacts": [artifact], "total_count": 1},
            {"path": ".github/workflows/other.yml", "event": "workflow_run", "head_branch": "main"},
        ]):
            self.assertTrue(d.delivery(key).ready)

    def test_failed_post_does_not_swallow_result_and_preserves_thread(self):
        os.environ["DISCORD_WEBHOOK_URL"] += "&thread_id=123"
        with patch.object(d, "read", side_effect=[TimeoutError(), {"id": ADMIN}]) as read:
            d.inspect(self.run, self.config, "decision", self.temp)
            with self.assertRaises(RuntimeError):
                d.send(self.run, self.config, self.temp)
            d.inspect(self.run, self.config, "completed", self.temp)
            d.send(self.run, self.config, self.temp)
        self.assertEqual(read.call_count, 2)
        self.assertTrue(read.call_args.args[0].full_url.endswith("?thread_id=123&wait=true"))

    def test_approval_time_and_long_comment(self):
        self.approvals = [dict(REVIEW, submitted_at="2026-12-13T15:00:00Z", comment="가" * 1025)]
        fields = self.message(self.finish()[0])["embeds"][0]["fields"]
        self.assertEqual(fields[1]["value"], "2026-12-14 00:00:00 KST")
        self.assertEqual("".join(f["value"] for f in fields if f["name"].startswith("승인 코멘트")), "가" * 1025)
        self.assertIn("/actions/runs/123/attempts/1", fields[-1]["value"])

    def test_observed_workflow_names_and_gates(self):
        workflows = ROOT / "workflows"
        observer = (workflows / "discord-deployment.yml").read_text(encoding="utf-8")
        for path, config in d.SOURCES.items():
            with self.subTest(workflow=path):
                directory = DEV_WORKFLOWS if config.branch == "dev" else workflows
                source = (directory / path).read_text(encoding="utf-8")
                name = next(line[5:].strip() for line in source.splitlines() if line.startswith("name:"))
                self.assertIn("      - " + name, observer.splitlines())
                for job in config.jobs:
                    self.assertTrue(any(line in ("  " + job + ":", "    name: " + job)
                                        for line in source.splitlines()), job)
                if config.protected:
                    self.assertIn("    environment: " + d.ENVIRONMENT, source.splitlines())

    def fake_clock(self):
        self.now = 0
        self.enterContext(patch.object(d.time, "monotonic", side_effect=lambda: self.now))
        d.time.sleep.side_effect = lambda seconds: setattr(self, "now", self.now + seconds)

    def put_claim(self, phase):
        key = d.claim_name(self.run, phase)
        self.artifacts.append({"name": key, "id": 52, "expired": False, "workflow_run": {"id": 987}})

    def test_live_decisions_before_completion_within_polling_target(self):
        self.fake_clock()
        self.run.update(status="in_progress", conclusion=None)
        for state in ("approved", "rejected"):
            for offset in (0.01, 7.5, 14.99):
                self.now = 0
                self.posts.clear()
                with patch.object(d, "decision", side_effect=lambda _: (
                        dict(REVIEW, state=state) if self.now >= offset else None)):
                    d.inspect(self.run, self.config, "decision", self.temp)
                d.send(self.run, self.config, self.temp)
                self.assertLessEqual(self.now - offset, 15)
                self.assertEqual(len(self.posts), 1)
                self.assertEqual(self.posts[0]["allowed_mentions"]["users"], [])
                self.assertEqual(self.run["status"], "in_progress")
                self.assertFalse(d.events(self.run, self.config, "completed"))

    def test_watch_expiry_then_successor_recovers_without_claiming_early(self):
        self.fake_clock()
        self.run["status"] = "waiting"
        self.approvals.clear()
        with patch.object(d, "WATCH_SECONDS", 45):
            d.inspect(self.run, self.config, "decision", self.temp)
        self.assertEqual(self.now, 45)
        self.assertFalse(self.output.exists())
        self.approvals.append(REVIEW)
        with tempfile.TemporaryDirectory() as next_runner:
            d.inspect(self.run, self.config, "decision", Path(next_runner))
            d.send(self.run, self.config, Path(next_runner))
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(self.now, 45)

    def test_shared_claim_suppresses_completion_and_observer_rerun_only_for_decision(self):
        self.run["status"] = "waiting"
        d.inspect(self.run, self.config, "decision", self.temp)
        d.send(self.run, self.config, self.temp)
        self.put_claim("decision")
        self.run["status"] = "completed"
        for _ in range(2):
            d.inspect(self.run, self.config, "decision", self.temp)
        d.inspect(self.run, self.config, "completed", self.temp)
        d.send(self.run, self.config, self.temp)
        self.assertEqual(len(self.posts), 2)
        self.assertEqual(self.output.read_text().splitlines(), [
            "claim=discord-deploy-123-1-decision", "receipt=SENT",
            "claim=discord-deploy-123-1-completed", "receipt=SENT"])

    def test_completion_catches_late_review_even_when_cancelled_or_skipped(self):
        self.run["conclusion"] = "cancelled"
        self.jobs[0]["conclusion"] = "skipped"
        with patch.object(d, "decision", side_effect=[None, None, dict(REVIEW, state="rejected")]):
            d.inspect(self.run, self.config, "decision", self.temp)
        d.send(self.run, self.config, self.temp)
        self.assertIn("거부", self.posts[0]["content"])
        self.assertEqual(d.events(self.run, self.config, "completed"), [])

    def test_cancelled_during_watch_does_not_invent_review(self):
        self.fake_clock()
        self.approvals.clear()
        self.run["conclusion"] = "cancelled"
        active = dict(self.run, status="waiting", conclusion=None)
        self.assertFalse(d.events(active, self.config, "decision"))
        self.assertLessEqual(self.now, 30)
        self.assertFalse(self.posts)

    def test_watch_resumes_after_transient_error(self):
        self.fake_clock()
        self.run["status"] = "waiting"
        with patch.object(d, "decision", side_effect=[TimeoutError(), REVIEW]):
            self.assertEqual(d.watch_decision(self.run), REVIEW)
        self.assertEqual(self.now, 15)

    def test_rescan_only_protected_sources_and_handoff_near_timeout(self):
        os.environ["GITHUB_RUN_ID"] = "888"
        rows = {"workflow_runs": [dict(self.run, status="waiting"),
                                  dict(self.run, id=222, path=".github/workflows/release.yml"),
                                  dict(self.run, id=333, head_repository=None)]}
        observers = {"workflow_runs": [{"id": 321}, {"id": 888}]}
        for age, expected in [(100, []), (d.WATCH_SECONDS - 600, [123])]:
            started = d.datetime.fromtimestamp(d.time.time() - age, d.KST)
            jobs = {"jobs": [{"name": "observe-123", "status": "in_progress",
                              "started_at": started.isoformat()}]}
            with patch.object(d, "github", side_effect=[rows, rows, observers, jobs]):
                self.assertEqual(d.recovery_ids(), expected)
        with patch.object(d, "github", side_effect=[rows, rows, {"workflow_runs": []}]):
            self.assertEqual(d.recovery_ids(), [123])

    def test_recovery_claim_accepted_and_external_workflow_rejected(self):
        self.put_claim("decision")
        key = d.claim_name(self.run, "decision")
        for branch, expected in (("main", True), ("dev", False)):
            with patch.object(d, "github", side_effect=[
                {"total_count": 1, "artifacts": self.artifacts},
                {"path": d.OBSERVER, "head_branch": branch, "event": "schedule"},
                {"total_count": 0, "artifacts": []},
            ]):
                self.assertEqual(not d.delivery(key).ready, expected)

    def test_rerun_recovers_original_review_without_attributing_it_to_attempt_two(self):
        os.environ["GITHUB_EVENT_NAME"] = "workflow_run"
        event = {"action": "in_progress", "workflow_run": dict(self.run, run_attempt=2)}
        self.assertIsNone(d.resolve(event, "requested"))
        self.assertIsNone(d.resolve(event, "completed"))
        with patch.object(d, "github", return_value=self.run) as get:
            original = d.resolve(event, "decision")
            get.assert_called_once_with("/actions/runs/123/attempts/1")
        self.assertEqual(d.claim_name(original, "decision"), "discord-deploy-123-1-decision")

    def test_schedule_rechecks_fresh_metadata_for_each_result_attempt(self):
        os.environ.update(GITHUB_EVENT_NAME="schedule", SOURCE_ID="123", SOURCE_ATTEMPT="1")
        self.assertEqual(d.resolve({}, "decision"), self.run)
        self.assertEqual(d.resolve({}, "completed"), self.run)
        self.run["run_attempt"] = 2
        self.assertIsNone(d.resolve({}, "completed"))
        self.run["run_attempt"] = 1
        self.run["head_branch"] = "unsafe"
        self.assertIsNone(d.resolve({}, "decision"))

    def test_cli_handoff_reads_only_local_snapshot_without_archive_mention(self):
        event = self.temp / "event.json"
        event.write_text(json.dumps({"workflow_run": dict(self.run, status="waiting"),
                                     "action": "requested"}), encoding="utf8")
        os.environ.update(GITHUB_EVENT_PATH=str(event), RUNNER_TEMP=str(self.temp),
                          GITHUB_REPOSITORY=d.REPO, GITHUB_EVENT_NAME="workflow_run")
        for cmd in ("inspect", "send"):
            with patch.object(sys, "argv", ["notify", cmd, "decision"]):
                d.main()
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(self.posts[0]["allowed_mentions"]["users"], [])

    def test_conditional_poll_uses_cached_data_only_on_304(self):
        class Response(io.StringIO):
            headers = {"ETag": '"version1"'}
        url = d.API + "/actions/runs/123/approvals"
        # Exercise the actual read function behind the test double.
        with patch.dict(d._ETAGS, {}, clear=True), patch.object(d, "build_opener") as opener:
            opener.return_value.open.side_effect = [
                Response(json.dumps([REVIEW])), d.HTTPError(url, 304, "same", {}, None)]
            second = d.Request(url)
            self.assertEqual(REAL_READ(d.Request(url)), [REVIEW])
            self.assertEqual(REAL_READ(second), [REVIEW])
            self.assertEqual(second.get_header("If-none-match"), '"version1"')

    def test_recent_completion_only_after_activation_and_not_already_claimed(self):
        old = dict(self.run, updated_at="2026-12-14T00:00:00Z")
        recent = dict(self.run, id=124, updated_at="2026-12-14T00:45:00Z")
        now = d.datetime.fromisoformat("2026-12-14T00:55:00Z").timestamp()
        for claimed in (False, True):
            with patch.object(d.time, "time", return_value=now), patch.object(
                    d, "delivery", return_value=d.Delivery("test", "key", not claimed)), patch.object(
                    d, "decision", return_value=REVIEW) as decision, patch.object(
                    d, "outcome", return_value=[{"kind": "success"}]), patch.object(
                    d, "github", side_effect=[{"created_at": "2026-12-14T00:30:00Z"},
                        {"workflow_runs": [recent, old]}] + [{"workflow_runs": []}] * 4):
                reviews, results = d.recent_unclaimed()
                self.assertEqual(reviews, set() if claimed else {124})
                self.assertEqual(results, [] if claimed else [{"id": 124, "attempt": 1}])
                decision.assert_called_once_with(124)

    def test_low_api_budget_reserves_capacity_for_deployment(self):
        class Response(io.StringIO):
            headers = {"X-RateLimit-Remaining": "149"}
        with patch.object(d, "build_opener") as opener:
            opener.return_value.open.return_value = Response("[]")
            with self.assertRaisesRegex(RuntimeError, "Low shared API budget"):
                REAL_READ(d.Request(d.API + "/actions/runs/123/approvals"))

    def test_repeat_api_outage_releases_observer_for_recovery(self):
        self.fake_clock()
        self.run["status"] = "waiting"
        with patch.object(d, "decision", side_effect=TimeoutError()):
            with self.assertRaisesRegex(RuntimeError, "observer lock"):
                d.watch_decision(self.run)
        self.assertEqual(self.now, 30)

    def test_virtual_long_wait_across_runner_boundaries(self):
        # Zero network and runner startup time. Measure polling delay only.
        run = dict(self.run, status="waiting")
        for state in ("approved", "rejected"):
            now = [0]
            target = 30 * 86400 - 1
            def advance(seconds):
                now[0] += seconds

            def review(_):
                return {"state": state} if now[0] >= target else None

            with patch.object(d.time, "monotonic", lambda: now[0]), patch.object(
                    d.time, "sleep", advance), patch.object(d, "github", lambda _: run), patch.object(
                    d, "decision", review):
                for _ in range(143):
                    self.assertIsNone(d.watch_decision(run))
                self.assertEqual(d.watch_decision(run)["state"], state)
                self.assertLessEqual(now[0] - target, 15)

    def save_state(self, key, receipt=None, number=314):
        self.artifacts.append({"name": key, "id": number, "expired": False, "workflow_run": {"id": 987}})
        if receipt:
            self.receipts.append({"name": f"discord-receipt-{number}-{receipt}", "expired": False})

    def test_delivery_state_and_missing_receipt_fail_closed(self):
        key = d.claim_name(self.run, "decision")
        self.assertEqual(d.delivery(key), d.Delivery("PENDING", key, True))
        self.save_state(key)
        self.assertEqual(d.delivery(key), d.Delivery("UNKNOWN", key))
        self.receipts.append({"name": "discord-receipt-999-FAILED-0", "expired": False})
        self.assertFalse(d.delivery(key).ready)
        self.receipts.append({"name": "discord-receipt-314-SENT", "expired": False})
        self.assertEqual(d.delivery(key), d.Delivery("SENT", key))
        self.receipts.append({"name": "discord-receipt-314-FAILED-0", "expired": False})
        self.assertEqual(d.delivery(key), d.Delivery("UNKNOWN", key))

    def test_only_explicit_failures_allow_bounded_retries(self):
        key = d.claim_name(self.run, "completed")
        self.save_state(key, "FAILED-1000")
        with patch.object(d.time, "time", return_value=990):
            self.assertEqual(d.delivery(key), d.Delivery("FAILED", key))
        self.assertEqual(d.delivery(key), d.Delivery("PENDING", key + "-retry2", True))
        self.save_state(key + "-retry2", "FAILED-0", 315)
        self.assertTrue(d.delivery(key).ready)
        self.save_state(key + "-retry3", "FAILED-0", 316)
        self.assertEqual(d.delivery(key), d.Delivery("FAILED", key + "-retry3"))

    def test_missing_mapping_recovered_before_discord_post(self):
        key = d.claim_name(self.run, "decision")
        d.inspect(self.run, self.config, "decision", self.temp)
        with patch.dict(os.environ, {"DISCORD_USER_MAP": "{}"}), self.assertRaises(RuntimeError):
            d.send(self.run, self.config, self.temp)
        self.assertEqual(self.posts, [])
        self.assertIn("receipt=FAILED-0", self.output.read_text())
        self.save_state(key, "FAILED-0")
        d.inspect(self.run, self.config, "decision", self.temp)
        self.assertIn("claim=" + key + "-retry2", self.output.read_text())
        d.send(self.run, self.config, self.temp)
        self.save_state(key + "-retry2", "SENT", 315)
        self.assertFalse(d.delivery(key).ready)
        self.assertEqual(len(self.posts), 1)

    def test_discord_rejections_versus_ambiguous_post(self):
        d.inspect(self.run, self.config, "decision", self.temp)
        for status, expected in [(400, "FAILED-0"), (429, "FAILED-1060"), (500, "UNKNOWN"),
                                 (502, "UNKNOWN"), (408, "UNKNOWN")]:
            error = d.HTTPError("redacted", status, "test", {"Retry-After": "60"}, None)
            with error, patch.object(d.time, "time", return_value=1000), patch.object(
                    d, "read", side_effect=error), self.assertRaises(RuntimeError):
                d.send(self.run, self.config, self.temp)
            self.assertEqual(self.output.read_text().splitlines()[-1], "receipt=" + expected)
        for response, expected in [({}, "UNKNOWN"), ({"id": ADMIN, "mentions": [{"id": ADMIN}]}, "SENT")]:
            with patch.object(d, "read", return_value=response), self.assertRaises(RuntimeError):
                d.send(self.run, self.config, self.temp)
            self.assertEqual(self.output.read_text().splitlines()[-1], "receipt=" + expected)

    def test_retry_after_and_connection_failure_receipts(self):
        d.inspect(self.run, self.config, "decision", self.temp)
        for error, expected in [
            (d.HTTPError("redacted", 429, "", {"Retry-After": "bad"}, None), "FAILED-1900"),
            (d.HTTPError("redacted", 429, "", {"Retry-After": "12.4"}, None), "FAILED-1013"),
            (d.URLError(ConnectionRefusedError()), "FAILED-0"),
            (d.URLError(TimeoutError()), "UNKNOWN"),
            (d.URLError(ConnectionResetError()), "UNKNOWN"),
        ]:
            if isinstance(error, d.HTTPError):
                self.addCleanup(error.close)
            with patch.object(d.time, "time", return_value=1000), patch.object(
                    d, "read", side_effect=error), self.assertRaises(RuntimeError):
                d.send(self.run, self.config, self.temp)
            self.assertEqual(self.output.read_text().splitlines()[-1], "receipt=" + expected)

    def test_one_unavailable_listing_does_not_block_other_results(self):
        run = dict(self.run, path=".github/workflows/release.yml", updated_at="2026-12-14T00:45:00Z")
        now = d.datetime.fromisoformat("2026-12-14T00:55:00Z").timestamp()
        pages = [{"created_at": "2026-12-14T00:00:00Z"}, TimeoutError(), {"workflow_runs": []},
                 {"workflow_runs": [run]}, {"total_count": 0, "artifacts": []},
                 {"jobs": [{"name": "publish", "conclusion": "success"}]},
                 {"workflow_runs": []}, {"workflow_runs": []}]
        with patch.object(d.time, "time", return_value=now), patch.object(d, "github", side_effect=pages):
            self.assertEqual(d.recent_unclaimed(), (set(), [{"id": 123, "attempt": 1}]))

    def test_recovery_after_late_rejection_only_queues_decision(self):
        run = dict(self.run, conclusion="failure", updated_at="2026-12-14T00:45:00Z")
        self.jobs[0]["conclusion"] = "failure"
        now = d.datetime.fromisoformat("2026-12-14T00:55:00Z").timestamp()

        def read_api(path):
            if path.endswith("discord-deployment.yml"):
                return {"created_at": "2026-12-14T00:00:00Z"}
            if "/actions/workflows/" in path:
                return {"workflow_runs": [run] if "release-approval" in path else []}
            return self.get(path)

        with patch.object(d.time, "time", return_value=now), patch.object(d, "github", side_effect=read_api):
            self.approvals = []
            self.assertEqual(d.recent_unclaimed(), (set(), []))
            self.approvals = [dict(REVIEW, state="rejected")]
            self.assertEqual(d.recent_unclaimed(), ({123}, []))
            self.save_state(d.claim_name(run, "decision"), "SENT")
            self.assertEqual(d.recent_unclaimed(), (set(), []))

    def test_missing_review_never_turns_a_late_rejection_into_failure(self):
        self.run["conclusion"] = "failure"
        self.approvals = []
        for state in ("failure", "skipped", "cancelled"):
            self.jobs[0]["conclusion"] = state
            self.assertEqual(self.finish(), [])
        self.approvals = [dict(REVIEW, state="rejected")]
        self.assertEqual([e["kind"] for e in self.finish()], ["rejected"])

    def test_preflight_failure_is_conclusive_and_late_approval_unblocks_result(self):
        self.run["conclusion"] = "failure"
        self.approvals = []
        gate = self.jobs[0]
        gate["conclusion"] = "skipped"
        self.jobs.append({"name": "preflight", "conclusion": "failure"})
        self.assertTrue(self.finish()[0]["preflight"])
        self.jobs[-1]["conclusion"] = "success"
        gate["conclusion"] = "failure"
        self.assertFalse(self.finish())
        self.approvals = [REVIEW]
        self.assertEqual([e["kind"] for e in self.finish()], ["approved", "failure"])

    def test_recover_non_environment_result_for_success_and_failure(self):
        for conclusion in ("success", "failure"):
            run = dict(self.run, conclusion=conclusion, run_attempt=2, head_branch="main",
                       path=".github/workflows/monitoring-cd.yml", updated_at="2026-12-14T00:45:00Z")
            now = d.datetime.fromisoformat("2026-12-14T00:55:00Z").timestamp()
            def read_api(path):
                if path.endswith("discord-deployment.yml"):
                    return {"created_at": "2026-12-14T00:00:00Z"}
                if "/actions/workflows/" in path:
                    return {"workflow_runs": [run] if "monitoring-cd" in path else []}
                if path.endswith("/jobs?per_page=100"):
                    return {"jobs": [{"name": "MON01 실제 배포", "conclusion": conclusion}]}
                return self.get(path)
            with patch.object(d.time, "time", return_value=now), patch.object(d, "github", side_effect=read_api):
                self.assertEqual(d.recent_unclaimed(), (set(), [{"id": 123, "attempt": 2}]))
                self.save_state(d.claim_name(run, "completed"), "UNKNOWN")
                self.assertEqual(d.recent_unclaimed(), (set(), []))
                self.artifacts.clear()
                self.receipts.clear()

    def rerun_fixture(self, protected=False):
        self.calls = []
        self.first = dict(self.run, conclusion="failure", updated_at="2026-12-14T00:45:00Z")
        if not protected:
            self.first.update(head_branch="main", path=".github/workflows/monitoring-cd.yml",
                              name="MON01 모니터링 배포")
        self.latest = dict(self.first, run_attempt=2, conclusion="success", updated_at="2026-12-14T01:10:00Z")
        self.old_error = None
        self.attempts = {1: self.first, 2: self.latest}
        self.pages = [[self.latest]]
        now = d.datetime.fromisoformat("2026-12-14T01:15:00Z").timestamp()
        self.enterContext(patch.object(d.time, "time", return_value=now))
        os.environ.update(GITHUB_EVENT_NAME="schedule", SOURCE_ID="123")

        def read_api(path):
            self.calls.append(path)
            if path.endswith("discord-deployment.yml"):
                return {"created_at": "2026-12-13T00:00:00Z"}
            if path.startswith("/actions/workflows/"):
                self.assertNotIn("status=completed", path)
                name = self.latest["path"].split("/")[-1]
                if f"/{name}/" not in path:
                    return {"workflow_runs": []}
                page = int(path.rsplit("&page=", 1)[1])
                return {"workflow_runs": self.pages[page - 1], "total_count": sum(map(len, self.pages))}
            if path == "/actions/runs/123":
                return self.latest
            if path.startswith("/actions/runs/123/attempts/"):
                number = int(path.split("/")[5])
                if path.endswith("/jobs?per_page=100"):
                    return {"jobs": [{"name": "authorize" if protected else "MON01 실제 배포",
                                      "conclusion": self.attempts[number]["conclusion"],
                                      "completed_at": self.attempts[number]["updated_at"]}]}
                if number == 1 and self.old_error:
                    raise self.old_error
                return self.attempts[number]
            return self.get(path)

        self.enterContext(patch.object(d, "github", side_effect=read_api))

    def assert_recovery(self, *numbers):
        self.assertEqual(d.recent_unclaimed(), (set(), [{"id": 123, "attempt": n} for n in numbers]))

    def test_missing_failure_then_success_deliver_separately_once(self):
        self.rerun_fixture()
        self.assert_recovery(1, 2)
        # Activation + five lists + one historical GET + two keys + two job lists.
        self.assertEqual(len(self.calls), 11)
        for n in (1, 2):
            os.environ["SOURCE_ATTEMPT"] = str(n)
            run = d.resolve({}, "completed")
            cfg = d.source(run)
            d.inspect(run, cfg, "completed", self.temp)
            key = f"discord-deploy-123-{n}-completed"
            self.assertEqual((self.temp / "discord-claim.txt").read_text(), key)
            d.send(run, cfg, self.temp)
            self.save_state(key, "SENT", 400 + n)
        fields = [p["embeds"][0]["fields"] for p in self.posts]
        self.assertEqual([f[0]["value"] for f in fields], ["실제 서버 배포 실패", "실제 서버 배포 성공"])
        self.assertEqual([f[1]["value"] for f in fields],
                         ["2026-12-14 09:45:00 KST", "2026-12-14 10:10:00 KST"])
        self.assert_recovery()

    def test_already_sent_first_attempt_only_second_is_queued(self):
        self.rerun_fixture()
        self.save_state(d.claim_name(self.first, "completed"), "SENT")
        self.assert_recovery(2)

    def test_running_rerun_still_recovers_previous_failure(self):
        self.rerun_fixture()
        self.latest.update(status="in_progress", conclusion=None)
        self.assert_recovery(1)
        self.assertNotIn("/actions/runs/123/attempts/2/jobs?per_page=100", self.calls)

    def test_both_sent_no_additional_result_jobs(self):
        self.rerun_fixture()
        for n, run in self.attempts.items():
            self.save_state(d.claim_name(run, "completed"), "SENT", n)
        self.assert_recovery()
        self.assertFalse(any("/jobs?" in path for path in self.calls))

    def test_previous_attempt_cutoff_and_expired_run(self):
        self.rerun_fixture()
        self.first["updated_at"] = "2026-12-14T00:15:00Z"
        self.assert_recovery(1, 2)
        self.first["updated_at"] = "2026-12-14T00:14:59Z"
        self.assert_recovery(2)
        self.latest["updated_at"] = "2026-12-14T00:14:59Z"
        self.calls.clear()
        self.assert_recovery()
        self.assertEqual(len(self.calls), 6)

    def test_failed_or_mismatched_history_is_deferred_without_blocking_latest(self):
        self.rerun_fixture()
        with d.HTTPError("redacted", 503, "", {}, None) as unavailable:
            for self.old_error in (unavailable, TimeoutError()):
                self.assert_recovery(2)
        self.old_error = None
        for bad in ({"id": 456}, {"run_attempt": 2}, {"status": "queued"}, {"head_repository": None},
                    {"updated_at": "bad timestamp"}, {"path": None}):
            self.attempts[1] = dict(self.first, **bad)
            self.assert_recovery(2)
        self.attempts[1] = self.first
        self.assert_recovery(1, 2)

    def test_rejected_first_gate_never_attached_to_rerun(self):
        self.rerun_fixture(protected=True)
        self.approvals = [dict(REVIEW, state="rejected")]
        self.assertEqual(d.recent_unclaimed(), ({123}, []))
        self.assertIsNone(d.resolve({}, "requested"))
        self.assertEqual(d.resolve({}, "decision"), self.first)
        os.environ["SOURCE_ATTEMPT"] = "2"
        self.assertIsNone(d.resolve({}, "completed"))
        self.save_state(d.claim_name(self.first, "decision"), "SENT")
        self.assert_recovery()
        self.assertFalse(any("123-2-decision" in path for path in self.calls))

    def test_unknown_old_post_is_blocked_even_after_rerun(self):
        self.rerun_fixture()
        cfg = d.source(self.first)
        d.inspect(self.first, cfg, "completed", self.temp)
        with patch.object(d, "read", side_effect=TimeoutError()), self.assertRaises(RuntimeError):
            d.send(self.first, cfg, self.temp)
        self.assertEqual(self.output.read_text().splitlines()[-1], "receipt=UNKNOWN")
        self.save_state(d.claim_name(self.first, "completed"), "UNKNOWN")
        self.assert_recovery(2)

    def test_previous_failed_retry_respects_deadline_and_independent_keys(self):
        self.rerun_fixture()
        key = d.claim_name(self.first, "completed")
        now = int(d.time.time())
        self.save_state(key, f"FAILED-{now + 60}")
        self.save_state(d.claim_name(self.latest, "completed"), "SENT", 315)
        self.assert_recovery()
        with patch.object(d.time, "time", return_value=now + 60):
            self.assert_recovery(1)
            self.assertEqual(d.delivery(key).key, key + "-retry2")

    def test_reruns_on_later_page_and_repeated_rows(self):
        self.rerun_fixture()
        old = dict(self.first, updated_at="2026-12-12T00:00:00Z")
        self.pages = [[dict(old, id=i) for i in range(100)], [self.latest, self.latest]]
        self.assert_recovery(1, 2)
        self.assertEqual(len(self.calls), 12)
        self.assertEqual(self.calls.count("/actions/runs/123/attempts/1"), 1)

    def test_walk_back_until_first_expired_attempt(self):
        self.rerun_fixture()
        self.latest["run_attempt"] = 4
        self.attempts = {4: self.latest, 3: dict(self.first, run_attempt=3),
                         2: dict(self.first, run_attempt=2, updated_at="2026-12-14T00:00:00Z")}
        self.assert_recovery(3, 4)
        self.assertNotIn("/actions/runs/123/attempts/1", self.calls)

    def test_previous_jobs_unavailable_defers_only_that_attempt(self):
        self.rerun_fixture()
        read_api = d.github.side_effect

        def jobs_unavailable(path):
            if path == "/actions/runs/123/attempts/1/jobs?per_page=100":
                raise TimeoutError()
            return read_api(path)

        with patch.object(d, "github", side_effect=jobs_unavailable):
            self.assert_recovery(2)
        self.assert_recovery(1, 2)

    def test_prior_attempt_rate_limit_stops_scan(self):
        self.rerun_fixture()
        with d.HTTPError("redacted", 429, "", {}, None) as error:
            self.old_error = error
            with self.assertRaises(d.HTTPError):
                d.recent_unclaimed()
        self.assertFalse(self.posts)
