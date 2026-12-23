"""Offline checks of the real workflow entry points. Never read repository credentials."""
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import discord_channels as router
import discord_cards as cards
import discord_events as events
import discord_deployment as deployment
sys.path.pop(0)

REPO = "encore-ai-campus/MLO01-FINAL-1TEAM"
ADMIN, REVIEWER, HANSOL, GEONWOO = router.CHANNELS
USERS = {login: {"discord_id": str(100000000000000000 + n), "name": login}
         for n, login in enumerate(router.CHANNELS)}
STAMP = "2026-12-31T15:01:02Z"
KST = "2027-01-01 00:01:02 KST"
PUBLIC = "archive"


def uid(login):
    return USERS[login]["discord_id"]


class RoutingTest(unittest.TestCase):
    def setUp(self):
        self.log = self.enterContext(redirect_stdout(io.StringIO()))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.urls = {key: f"https://discord.com/api/webhooks/{n}/mock-only"
                     for n, key in enumerate([PUBLIC, *USERS], 1)}
        self.channels = {key: str(200000000000000000 + n) for n, key in enumerate(self.urls)}
        self.posts = []
        self.errors = {}
        self.lookup_errors = set()
        self.repository = {"full_name": REPO, "private": False, "visibility": "public"}
        self.enterContext(patch.object(cards, "VERIFIED_ARCHIVES", {(REPO, self.channels[PUBLIC])}))
        self.env = {"DISCORD_USER_MAP": json.dumps(USERS), "PR_MANAGER": ADMIN,
                    "GITHUB_EVENT_PATH": str(self.root / "event.json"), "GITHUB_RUN_ATTEMPT": "1",
                    "GITHUB_REPOSITORY": REPO, "GITHUB_TOKEN": "fake",
                    "GITHUB_API_URL": "https://api.github.com", "RUNNER_TEMP": str(self.root),
                    "GITHUB_OUTPUT": str(self.root / "output"), "DISCORD_WEBHOOK_URL": self.urls[PUBLIC],
                    "DISCORD_CHANNEL_ROUTING": "enabled", "ROUTER_READY": "true"}
        for login, suffix in router.CHANNELS.items():
            self.env["DISCORD_WEBHOOK_" + suffix] = self.urls[login]
        self.enterContext(patch.dict(os.environ, self.env, clear=True))
        self.enterContext(patch.object(sys, "path", sys.path.copy()))
        self.enterContext(patch.object(router, "exchange", side_effect=self.exchange))
        self.pr = {"number": 42, "title": "Example", "user": {"login": GEONWOO},
                   "head": {"ref": "test", "repo": {"full_name": REPO}},
                   "base": {"ref": "dev"}, "body": "body", "html_url": "https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/42",
                   "merged": True, "created_at": STAMP, "merged_at": STAMP}

    def exchange(self, url, msg=None):
        login = next(key for key in self.urls if self.urls[key] == url)
        if msg is None:
            if login in self.lookup_errors:
                raise TimeoutError(url)
            return {"id": urlsplit(url).path.split("/")[-2], "channel_id": self.channels[login], "type": 1}
        self.posts.append((login, msg))
        error = self.errors.get(login)
        if isinstance(error, int):
            with HTTPError(url, error, "mock", {"Retry-After": "60"}, None) as failure:
                raise failure
        if isinstance(error, Exception):
            raise error
        if isinstance(error, dict):
            return error
        return {"id": "123456789012345678", "mentions": [{"id": x} for x in msg["allowed_mentions"]["users"]]}

    def workflow(self, name, event):
        event["repository"] = self.repository
        if name == "comment-notify":
            event["issue"]["pull_request"] = {}
            event["action"] = "created"
            kind = "issue_comment"
        elif name == "main-approval":
            event["action"] = "submitted"
            event["review"]["state"] = "approved"
            kind = "pull_request_review"
        else:
            kind = "pull_request_review" if event["action"] == "submitted" else "pull_request"
        os.environ["GITHUB_EVENT_NAME"] = kind
        Path(self.env["GITHUB_EVENT_PATH"]).write_text(json.dumps(event), encoding="utf-8")
        with patch.object(events, "github", return_value=self.pr):
            events.main()

    def assert_destinations(self, *recipients):
        self.assertCountEqual([login for login, _ in self.posts], [*recipients, PUBLIC])
        self.assertEqual(self.posts[-1][0], PUBLIC)
        for login, msg in self.posts:
            ids = [] if login == PUBLIC else [uid(login)]
            self.assertEqual(msg["allowed_mentions"], {"parse": [], "users": ids})
            self.assertEqual(msg["content"].count("<@"), len(ids))
            for user in ids:
                self.assertIn(f"<@{user}>", msg["content"])
            self.assertEqual(msg["embeds"], self.posts[-1][1]["embeds"])

    def test_pr_events_preserve_payload_and_select_recipient(self):
        for action, state, who in [
            ("opened", "", ADMIN), ("ready_for_review", "", ADMIN), ("assigned", "", HANSOL),
            ("review_requested", "", REVIEWER), ("closed", "", GEONWOO),
            ("submitted", "approved", GEONWOO), ("submitted", "changes_requested", GEONWOO),
            ("submitted", "commented", GEONWOO),
        ]:
            with self.subTest(action=action, state=state):
                self.posts.clear()
                self.workflow("notify", {"action": action, "pull_request": self.pr,
                              "assignee": {"login": HANSOL}, "requested_reviewer": {"login": REVIEWER},
                              "sender": {"login": ADMIN}, "review": {"id": 7, "state": state, "submitted_at": STAMP,
                              "body": "review", "html_url": "https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/42#pullrequestreview-7"}})
                self.assert_destinations(who)
                embed = self.posts[-1][1]["embeds"][0]
                self.assertEqual(embed["title"], "PR #42 | Example")
                self.assertTrue(all(x["inline"] for x in embed["fields"][:2]))
                if state:
                    self.assertEqual(embed["fields"][1]["value"], KST)
                    self.assertEqual(embed["fields"][-2]["value"], "review")
                    self.assertEqual(embed["url"], "https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/42#pullrequestreview-7")

    def test_main_approval(self):
        self.pr["base"]["ref"] = "main"
        self.workflow("main-approval", {"pull_request": self.pr,
                      "review": {"user": {"login": REVIEWER}, "submitted_at": STAMP, "id": 7}})
        self.assert_destinations(GEONWOO)

    def comment(self, body):
        self.workflow("comment-notify", {"issue": {"number": 42}, "comment": {"id": 901,
                      "body": body, "author_association": "MEMBER", "created_at": STAMP,
                      "html_url": "https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/42#issuecomment-901", "user": {"type": "User", "login": ADMIN}}})

    def test_comment_multiple_mentions_duplicates_sender_and_broadcast(self):
        body = "@rlaskaehd @HANSOLSMART @rlaskaehd @gururr-lab @everyone"
        self.comment(body)
        self.assert_destinations(REVIEWER, HANSOL)
        embeds = self.posts[-1][1]["embeds"]
        self.assertEqual(embeds[0]["fields"][1]["value"], KST)
        self.assertEqual(embeds[0]["fields"][-2]["value"], body.replace("@", "＠"))
        self.assertEqual(embeds[0]["url"], "https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/42#issuecomment-901")

    def test_comment_without_explicit_mention(self):
        self.comment("please check")
        self.assert_destinations(GEONWOO)

    def test_comment_without_valid_target_still_archived(self):
        self.comment("@everyone")
        self.assert_destinations()

    def test_different_webhooks_same_channel_grouped_once(self):
        self.channels[HANSOL] = self.channels[REVIEWER]
        self.comment("@rlaskaehd @hansolsmart")
        self.assertEqual(len(self.posts), 2)
        self.assertEqual(self.posts[0][1]["allowed_mentions"]["users"], [uid(REVIEWER), uid(HANSOL)])
        self.assertFalse(self.posts[1][1]["allowed_mentions"]["users"])

    def test_archive_alias_missing_secret_and_metadata_error(self):
        self.channels[HANSOL] = self.channels[PUBLIC]
        self.lookup_errors.add(REVIEWER)
        del os.environ["DISCORD_WEBHOOK_GEONWOO"]
        with self.assertRaisesRegex(SystemExit, "verification"):
            self.comment("@hansolsmart @rlaskaehd @natural0448")
        self.assert_destinations()
        self.assertIn("failed_mentions=3", self.log.getvalue())

    def test_definite_failure_is_reported_without_public_ping(self):
        for code in [400, 403, 404, 429]:
            self.posts.clear()
            self.errors[HANSOL] = code
            with self.assertRaisesRegex(SystemExit, "verification"):
                self.comment("@hansolsmart @rlaskaehd")
            self.assert_destinations(HANSOL, REVIEWER)
            self.assertIn("failed_mentions=1", self.log.getvalue())
        self.assertNotIn("mock-only", self.log.getvalue())

    def test_unknown_never_repeats_a_ping(self):
        for failure in [TimeoutError("mock-only"), 500, 408, {}, {"id": uid(ADMIN), "mentions": []}]:
            self.posts.clear()
            self.errors[REVIEWER] = failure
            with self.assertRaisesRegex(SystemExit, "verification"):
                self.comment("@rlaskaehd")
            self.assert_destinations(REVIEWER)
        self.assertNotIn("mock-only", self.log.getvalue())

    def test_workflow_rerun_cannot_repeat_a_post(self):
        os.environ["GITHUB_RUN_ATTEMPT"] = "2"
        with self.assertRaisesRegex(SystemExit, "replay"):
            self.comment("@rlaskaehd")
        self.assertFalse(self.posts)

    def test_public_failure_after_personal_success_does_not_repeat_ping(self):
        self.errors[PUBLIC] = 403
        with self.assertRaisesRegex(SystemExit, "verification"):
            self.comment("@rlaskaehd")
        self.assert_destinations(REVIEWER)
        self.assertIn("UNKNOWN PR #42", self.log.getvalue())
        self.assertIn("archive=FAILED", self.log.getvalue())

    def deployment(self, kind, requester=GEONWOO):
        run = {"id": 321, "run_number": 4, "run_attempt": 1, "name": "test",
               "head_branch": "dev", "repository": self.repository, "requester": requester}
        item = {"kind": kind, "noticed": 0, "detected": KST, "timestamp": STAMP,
                "reviewers": [REVIEWER], "review": {"user": {"login": REVIEWER}, "comment": "verified"}}
        (self.root / "discord-claim.txt").write_text("key")
        (self.root / "discord-batch.json").write_text(json.dumps([item]))
        cfg = deployment.SOURCES["release-approval.yml"]
        with patch.object(deployment, "current_pending", return_value={
                "reviewers": [{"type": "User", "reviewer": {"login": REVIEWER}}]}):
            deployment.send(run, cfg, self.root)

    def test_deployment_request_decisions_and_results(self):
        for kind in ("pending", "approved", "rejected", "success", "failure"):
            self.posts.clear()
            self.deployment(kind)
            self.assert_destinations(*([REVIEWER] if kind == "pending" else [GEONWOO, ADMIN]))
            fields = self.posts[-1][1]["embeds"][0]["fields"]
            self.assertEqual(fields[1]["value"], KST)
            self.assertEqual(fields[-2]["value"], "verified")

    def test_requester_is_also_manager(self):
        self.deployment("approved", ADMIN)
        self.assert_destinations(ADMIN)

    def test_partial_success_does_not_authorize_replay(self):
        self.errors[PUBLIC] = 403
        with self.assertRaises(RuntimeError):
            self.deployment("success")
        self.assertEqual((self.root / "discord-receipt.txt").read_text(), "key UNKNOWN")

    def test_all_posts_rejected_retain_retry_deadline(self):
        self.errors.update({ADMIN: 403, GEONWOO: 429, PUBLIC: 403})
        with self.assertRaises(RuntimeError):
            self.deployment("failure")
        self.assertTrue((self.root / "discord-receipt.txt").read_text().startswith("key FAILED-"))

    def test_deployment_unknown_does_not_repeat_requester_mention(self):
        self.errors[GEONWOO] = TimeoutError()
        with self.assertRaises(RuntimeError):
            self.deployment("rejected")
        self.assert_destinations(GEONWOO, ADMIN)
        self.assertEqual((self.root / "discord-receipt.txt").read_text(), "key UNKNOWN")

    def test_deployment_rejection_preserves_one_silent_archive(self):
        self.errors[GEONWOO] = 403
        with self.assertRaises(RuntimeError):
            self.deployment("approved")
        self.assert_destinations(GEONWOO, ADMIN)
        self.assertIn("failed_mentions=1", self.log.getvalue())
        self.assertEqual((self.root / "discord-receipt.txt").read_text(), "key UNKNOWN")

    def test_deployment_rollback_uses_original_public_policy(self):
        os.environ.pop("DISCORD_CHANNEL_ROUTING")
        with patch.object(deployment, "post", return_value=("123456789012345678", 1)) as public:
            self.deployment("approved")
        public.assert_called_once()
        self.assertEqual(public.call_args.args[0]["allowed_mentions"]["users"], [])
        self.assertFalse(self.posts)

    def test_no_redirect_or_credentials_in_diagnostics(self):
        with self.assertRaises(ValueError):
            router.endpoint("https://example.org/invalid")
        self.assertIsNone(router.NoRedirect().redirect_request())
        self.assertTrue(router.endpoint(self.urls[ADMIN] + "?wait=false", True).endswith("?wait=true"))

    def test_unmapped_pr_recipient_keeps_public_record(self):
        self.workflow("notify", {"action": "assigned", "pull_request": self.pr,
                      "assignee": {"login": "unmapped"}, "sender": {"login": ADMIN}})
        self.assert_destinations()
        self.assertNotIn("None", self.posts[0][1]["content"])

    def test_unavailable_public_metadata_never_leaks_personal_content(self):
        self.lookup_errors.add(PUBLIC)
        with self.assertRaisesRegex(SystemExit, "verification"):
            self.comment("@hansolsmart private text")
        self.assert_destinations()
        self.assertNotIn("private text", str(self.posts))
        self.assertNotIn("Example", str(self.posts))

    def test_triggering_actor_preserved_for_scheduled_attempt(self):
        run = {"id": 321, "run_number": 4, "run_attempt": 2, "name": "MON01 모니터링 배포",
               "head_branch": "main", "actor": {"login": ADMIN}, "triggering_actor": {"login": HANSOL},
               "path": ".github/workflows/monitoring-cd.yml", "event": "workflow_dispatch",
               "repository": {"full_name": REPO}, "head_repository": {"full_name": REPO},
               "status": "completed", "conclusion": "success"}
        Path(self.env["GITHUB_EVENT_PATH"]).write_text("{}", encoding="utf-8")
        os.environ.update(GITHUB_REPOSITORY=REPO, GITHUB_EVENT_NAME="schedule",
                          SOURCE_ID="321", SOURCE_ATTEMPT="2")
        with patch.object(deployment, "github", side_effect=[run, {"total_count": 0, "artifacts": []},
                          {"jobs": [{"name": "MON01 실제 배포", "conclusion": "success", "completed_at": STAMP}]}]):
            for cmd in ("inspect", "send"):
                with patch.object(sys, "argv", ["test", cmd, "completed"]):
                    deployment.main()
        self.assert_destinations(HANSOL, ADMIN)

    def test_secret_scope_and_checkout_ref(self):
        for name in ("notify", "comment-notify", "main-approval", "deployment", "results"):
            raw = (ROOT / "workflows" / f"discord-{name}.yml").read_text(encoding="utf-8")
            self.assertNotIn("head.sha", raw)
            self.assertIn("persist-credentials: false", raw)
            if name not in ("deployment", "results"):
                self.assertIn("github.event.pull_request.base.sha || github.sha", raw)
            for suffix in router.CHANNELS.values():
                self.assertEqual(raw.count("vars.DISCORD_CHANNEL_ROUTING == 'enabled' && secrets.DISCORD_WEBHOOK_" + suffix),
                                 3 if name == "deployment" else 1)
