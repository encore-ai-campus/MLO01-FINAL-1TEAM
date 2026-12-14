import io
import json
import os
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from textwrap import dedent
from unittest.mock import mock_open, patch

REPO = "example/project"
DISCORD_ID = "123456789012345678"
USER_MAP = json.dumps({
    "author": {"name": "Author", "discord_id": "987654321098765432"},
    "manager": {"name": "Manager", "discord_id": DISCORD_ID},
})
WORKFLOW = Path(__file__).resolve().parents[1] / "workflows" / "discord-notify.yml"
HEREDOC = WORKFLOW.read_text(encoding="utf-8").split("python3 <<'PY'\n", 1)[1]
SCRIPT = compile(dedent(HEREDOC.split("\n          PY", 1)[0]), str(WORKFLOW), "exec")


class FixedClock(datetime):
    @classmethod
    def now(cls, zone):
        return cls(2026, 12, 14, 0, 9, tzinfo=timezone.utc).astimezone(zone)


def run_workflow(event, webhook_requests):
    def urlopen(request, *, timeout):
        if request.get_method() == "POST":
            webhook_requests.append(request)
        return WebhookResponse()

    env = {
        "GITHUB_EVENT_PATH": "event.json",
        "GITHUB_REPOSITORY": REPO,
        "GITHUB_API_URL": "https://api.github.com",
        "GITHUB_TOKEN": "test-token",
        "DISCORD_WEBHOOK_URL": "https://discord.invalid/webhook",
        "DISCORD_USER_MAP": USER_MAP,
        "PR_MANAGER": "manager",
    }
    stdout = io.StringIO()
    namespace = {"__name__": "__main__"}
    with (
        patch.dict(os.environ, env, clear=True),
        patch("builtins.open", mock_open(read_data=json.dumps(event))),
        patch("datetime.datetime", FixedClock),
        patch("urllib.request.urlopen", side_effect=urlopen),
        redirect_stdout(stdout),
    ):
        exec(SCRIPT, namespace)
    return stdout.getvalue()


class WebhookResponse(io.StringIO):
    status = 204


class DiscordPrNotificationTest(unittest.TestCase):
    def setUp(self):
        self.author_id = json.loads(USER_MAP)["author"]["discord_id"]
        self.pr = {
            "number": 7,
            "title": "Improve notifications",
            "html_url": "https://github.com/example/project/pull/7",
            "body": "PR description",
            "user": {"login": "author"},
            "head": {"ref": "fix/notifications", "repo": {"full_name": REPO}},
            "base": {"ref": "dev"},
            "created_at": "2026-12-13T14:59:59Z",
            "updated_at": "2026-12-14T00:08:00Z",
            "closed_at": "2026-12-14T00:01:00Z",
            "merged_at": "2026-12-31T15:00:00Z",
            "merged": True,
        }
        self.review = {
            "state": "approved",
            "submitted_at": "2026-12-13T19:07:00.347-05:00",
            "html_url": "https://github.com/example/project/pull/7#pullrequestreview-42",
            "body": "Review body",
        }

    def sent_payload(self, action):
        event = {
            "action": action,
            "pull_request": self.pr,
            "review": self.review,
            "assignee": {"login": "manager"},
            "requested_reviewer": {"login": "manager"},
            "sender": {"login": "manager"},
        }
        requests = []
        log = run_workflow(event, requests)
        self.assertIn("Discord API response: 204", log)
        self.assertEqual(len(requests), 1)
        return json.loads(requests[0].data)

    def test_pr_open_date_boundary_and_existing_payload(self):
        payload = self.sent_payload("opened")
        self.assertEqual(payload["content"].splitlines(), [
            "발생 일시: 2026-12-13 23:59:59 KST",
            f"<@{DISCORD_ID}> 새로운 PR이 등록되었습니다.",
        ])
        self.assertEqual(payload["allowed_mentions"], {"parse": [], "users": [DISCORD_ID]})
        self.assertEqual(payload["embeds"][0]["title"], "PR #7 | Improve notifications")
        self.assertEqual(payload["embeds"][0]["url"], self.pr["html_url"])

        self.pr["created_at"] = "2026-12-13T15:00:00Z"
        self.assertEqual(self.sent_payload("opened")["content"].splitlines()[0],
                         "발생 일시: 2026-12-14 00:00:00 KST")

    def test_pr_merge_uses_merged_timestamp_at_year_boundary(self):
        self.assertEqual(self.sent_payload("closed")["content"].splitlines()[0],
                         "발생 일시: 2027-01-01 00:00:00 KST")

    def test_each_review_state_uses_submission_timestamp(self):
        states = {
            "approved": "PR 리뷰가 승인되었습니다.",
            "changes_requested": "PR 수정이 요청되었습니다.",
            "commented": "PR 리뷰 코멘트가 등록되었습니다.",
        }
        for state, message in states.items():
            with self.subTest(state=state):
                self.review["state"] = state
                payload = self.sent_payload("submitted")
                self.assertEqual(payload["content"].splitlines(), [
                    "발생 일시: 2026-12-14 09:07:00 KST",
                    f"<@{self.author_id}> {message}",
                ])
                embed = payload["embeds"][0]
                self.assertEqual(embed["url"], self.review["html_url"])
                body = next(field["value"] for field in embed["fields"] if field["name"] == "본문")
                self.assertEqual(body, self.review["body"])

    def test_actions_without_event_timestamp_use_labeled_send_time(self):
        for action in ("ready_for_review", "assigned", "review_requested"):
            with self.subTest(action=action):
                self.assertEqual(self.sent_payload(action)["content"].splitlines()[0],
                                 "알림 전송 시각: 2026-12-14 09:09:00 KST")

    def test_missing_or_invalid_event_timestamp_uses_labeled_send_time(self):
        del self.pr["merged_at"]
        self.assertEqual(self.sent_payload("closed")["content"].splitlines()[0],
                         "알림 전송 시각: 2026-12-14 09:09:00 KST")
        for timestamp in (None, "", "invalid", "2026-12-14T00:07:00", 1234):
            with self.subTest(timestamp=timestamp):
                self.review["submitted_at"] = timestamp
                self.assertEqual(self.sent_payload("submitted")["content"].splitlines()[0],
                                 "알림 전송 시각: 2026-12-14 09:09:00 KST")
