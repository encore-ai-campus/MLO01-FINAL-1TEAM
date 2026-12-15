"""Offline checks of the real workflow entry points. Never read repository credentials."""
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from textwrap import dedent
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import discord_channels as router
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
        self.env = {"DISCORD_USER_MAP": json.dumps(USERS), "PR_MANAGER": ADMIN,
                    "GITHUB_EVENT_PATH": str(self.root / "event.json"), "GITHUB_RUN_ATTEMPT": "1",
                    "GITHUB_REPOSITORY": REPO, "GITHUB_TOKEN": "fake",
                    "GITHUB_API_URL": "https://api.github.com", "DISCORD_WEBHOOK_URL": self.urls[PUBLIC],
                    "DISCORD_CHANNEL_ROUTING": "enabled", "ROUTER_READY": "true"}
        for login, suffix in router.CHANNELS.items():
            self.env["DISCORD_WEBHOOK_" + suffix] = self.urls[login]
        self.enterContext(patch.dict(os.environ, self.env, clear=True))
        self.enterContext(patch.object(sys, "path", sys.path.copy()))
        self.enterContext(patch.object(router, "exchange", side_effect=self.exchange))
        self.pr = {"number": 42, "title": "Example", "user": {"login": GEONWOO},
                   "head": {"ref": "test", "repo": {"full_name": REPO}},
                   "base": {"ref": "dev"}, "body": "body", "html_url": "https://example.org/pr",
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
        path = ROOT / "workflows" / f"discord-{name}.yml"
        raw = path.read_text(encoding="utf-8")
        code = dedent(raw.split("python3 <<'PY'\n", 1)[1].split("\n          PY", 1)[0])
        Path(self.env["GITHUB_EVENT_PATH"]).write_text(json.dumps(event), encoding="utf-8")
        with patch("urllib.request.urlopen", return_value=io.StringIO(json.dumps(self.pr))), \
                self.assertRaises(SystemExit) as stop:
            exec(compile(code, str(path), "exec"), {})
        if stop.exception.code != 0:
            raise stop.exception

    def assert_destinations(self, *recipients, fallback=()):
        self.assertCountEqual([login for login, _ in self.posts], [*recipients, PUBLIC])
        self.assertEqual(self.posts[-1][0], PUBLIC)
        for login, msg in self.posts:
            ids = list(map(uid, fallback)) if login == PUBLIC else [uid(login)]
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
                              "sender": {"login": ADMIN}, "review": {"state": state, "submitted_at": STAMP,
                              "body": "review", "html_url": "https://example.org/review"}})
                self.assert_destinations(who)
                embed = self.posts[-1][1]["embeds"][0]
                self.assertEqual(embed["title"], "PR #42 | Example")
                self.assertTrue(all(x["inline"] for x in embed["fields"][:2]))
                if state:
                    self.assertEqual(embed["fields"][1]["value"], KST)
                    self.assertEqual(embed["fields"][-1]["value"], "review")
                    self.assertEqual(embed["url"], "https://example.org/review")

    def test_main_approval(self):
        self.pr["base"]["ref"] = "main"
        self.workflow("main-approval", {"pull_request": self.pr,
                      "review": {"user": {"login": REVIEWER}, "submitted_at": STAMP, "id": 7}})
        self.assert_destinations(GEONWOO)

    def comment(self, body):
        self.workflow("comment-notify", {"issue": {"number": 42}, "comment": {"id": 901,
                      "body": body, "author_association": "MEMBER", "created_at": STAMP,
                      "html_url": "https://example.org/comment", "user": {"type": "User", "login": ADMIN}}})

    def test_comment_multiple_mentions_duplicates_sender_and_broadcast(self):
        body = "@rlaskaehd @HANSOLSMART @rlaskaehd @gururr-lab @everyone"
        self.comment(body)
        self.assert_destinations(REVIEWER, HANSOL)
        embeds = self.posts[-1][1]["embeds"]
        self.assertEqual(embeds[0]["fields"][1]["value"], KST)
        self.assertEqual(embeds[1]["description"], body)
        self.assertEqual(embeds[0]["url"], "https://example.org/comment")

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
        self.comment("@hansolsmart @rlaskaehd @natural0448")
        self.assert_destinations(fallback=(HANSOL, REVIEWER, GEONWOO))

    def test_definite_failure_falls_back_only_for_failed_user(self):
        for code in [400, 403, 404, 429]:
            self.posts.clear()
            self.errors[HANSOL] = code
            self.comment("@hansolsmart @rlaskaehd")
            self.assert_destinations(HANSOL, REVIEWER, fallback=(HANSOL,))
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

    def test_unavailable_router_uses_original_public_path_once(self):
        os.environ["ROUTER_READY"] = "false"
        event = {"action": "opened", "pull_request": self.pr, "sender": {"login": ADMIN}}
        Path(self.env["GITHUB_EVENT_PATH"]).write_text(json.dumps(event), encoding="utf-8")
        path = ROOT / "workflows" / "discord-notify.yml"
        code = dedent(path.read_text(encoding="utf-8").split("python3 <<'PY'\n", 1)[1].split("\n          PY", 1)[0])
        with patch("urllib.request.urlopen") as post:
            exec(compile(code, str(path), "exec"), {})
        self.assertEqual(post.call_count, 1)
        request = post.call_args.args[0]
        self.assertEqual(request.full_url, self.urls[PUBLIC])
        self.assertEqual(json.loads(request.data)["allowed_mentions"]["users"], [uid(ADMIN)])
        self.assertFalse(self.posts)

    def test_secret_scope_and_checkout_ref(self):
        for name in ("notify", "comment-notify", "main-approval"):
            raw = (ROOT / "workflows" / f"discord-{name}.yml").read_text(encoding="utf-8")
            self.assertNotIn("head.sha", raw)
            self.assertIn("persist-credentials: false", raw)
            self.assertIn("github.event.pull_request.base.sha || github.sha", raw)
            for suffix in router.CHANNELS.values():
                self.assertEqual(raw.count("vars.DISCORD_CHANNEL_ROUTING == 'enabled' && secrets.DISCORD_WEBHOOK_" + suffix),
                                 1)
