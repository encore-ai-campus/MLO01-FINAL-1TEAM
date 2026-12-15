import io
import json
import os
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from textwrap import dedent
from unittest.mock import mock_open, patch

WORKFLOW = Path(__file__).resolve().parents[1] / "workflows" / "discord-main-approval.yml"
SOURCE = WORKFLOW.read_text(encoding="utf-8")
SCRIPT = compile(dedent(SOURCE.split("python3 <<'PY'\n", 1)[1].split("\n          PY", 1)[0]),
                 str(WORKFLOW), "exec")
AUTHOR_ID = "987654321098765432"


class MainApprovalTest(unittest.TestCase):
    def setUp(self):
        self.pr = {
            "number": 42, "title": "Search", "user": {"login": "Author"},
            "html_url": "https://github.com/example/project/pull/42",
            "base": {"ref": "main"}, "head": {"ref": "fix/search", "repo": {"full_name": "example/project"}},
        }
        self.review = {
            "id": 123, "user": {"login": "reviewer"}, "state": "approved",
            "submitted_at": "2026-12-31T15:00:00Z", "body": "Approved @everyone",
            "html_url": self.pr["html_url"] + "#pullrequestreview-123",
        }
        self.users = {"author": {"discord_id": AUTHOR_ID, "name": "Author"}}
        self.response = {"id": "123456789012345678", "mentions": [{"id": AUTHOR_ID}]}
        self.requests = []

    def run_step(self):
        def send(request, *, timeout):
            self.requests.append(request)
            return io.StringIO(json.dumps(self.response))

        event = {"action": "submitted", "pull_request": self.pr, "review": self.review}
        env = {
            "GITHUB_EVENT_PATH": "event.json",
            "DISCORD_USER_MAP": json.dumps(self.users),
            "DISCORD_WEBHOOK_URL": "https://discord.invalid/webhook?wait=false",
        }
        output = io.StringIO()
        with (
            patch.dict(os.environ, env, clear=True),
            patch("builtins.open", mock_open(read_data=json.dumps(event))),
            patch("urllib.request.urlopen", side_effect=send),
            redirect_stdout(output),
        ):
            exec(SCRIPT, {})
        return output.getvalue()

    def test_only_submitted_approvals_for_same_repository_main_pr(self):
        self.assertIn("pull_request_review:\n    types: [submitted]", SOURCE)
        condition = SOURCE.split("if: >-", 1)[1].split("runs-on:", 1)[0]
        self.assertEqual(" ".join(condition.split()), (
            "github.event.pull_request.head.repo.full_name == github.repository && "
            "github.event.pull_request.base.ref == 'main' && "
            "github.event.review.state == 'approved'"
        ))

    def test_author_only_receives_one_approval_with_review_link(self):
        self.assertIn("SENT PR #42, review_id=123", self.run_step())
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.requests[0].full_url, "https://discord.invalid/webhook?wait=true")
        payload = json.loads(self.requests[0].data)
        self.assertEqual(payload["content"], f"<@{AUTHOR_ID}> PR 리뷰가 승인되었습니다.")
        self.assertEqual(payload["allowed_mentions"], {"parse": [], "users": [AUTHOR_ID]})
        embed = payload["embeds"][0]
        self.assertEqual(embed["url"], self.review["html_url"])
        self.assertEqual(embed["title"], "PR #42 | Search")
        self.assertEqual(embed["fields"][:2], [
            {"name": "이벤트", "value": "리뷰 승인", "inline": True},
            {"name": "발생 일시", "value": "2027-01-01 00:00:00 KST", "inline": True},
        ])
        self.assertEqual(embed["fields"][-1]["value"], self.review["body"])

    def test_missing_review_fields(self):
        for field in ("submitted_at", "body", "html_url"):
            del self.review[field]
        self.run_step()
        embed = json.loads(self.requests[0].data)["embeds"][0]
        self.assertEqual(embed["url"], self.pr["html_url"])
        self.assertEqual(embed["fields"][1]["name"], "알림 전송 시각")
        self.assertTrue(embed["fields"][1]["value"].endswith(" KST"))
        self.assertEqual(embed["fields"][-1]["value"], "별도의 리뷰 내용이 없습니다.")

    def test_unmapped_author_is_skipped(self):
        self.users.clear()
        with self.assertRaises(SystemExit) as result:
            self.run_step()
        self.assertEqual(result.exception.code, 0)
        self.assertEqual(self.requests, [])

    def test_missing_confirmation_fails_without_resending(self):
        self.response = {}
        with self.assertRaisesRegex(SystemExit, "invalid Discord message ID"):
            self.run_step()
        self.assertEqual(len(self.requests), 1)
