import json
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

from unittest.mock import patch

REPO = "example/project"
DISCORD_ID = "123456789012345678"
USER_MAP = json.dumps({
    "author": {"name": "Author", "discord_id": "987654321098765432"},
    "manager": {"name": "Manager", "discord_id": DISCORD_ID},
})
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import discord_events as events
import discord_cards as cards
sys.path.pop(0)


class FixedClock(datetime):
    @classmethod
    def now(cls, zone):
        return cls(2026, 12, 14, 0, 9, tzinfo=timezone.utc).astimezone(zone)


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
            "repository": {"full_name": REPO, "private": False, "visibility": "public"},
            "assignee": {"login": "manager"},
            "requested_reviewer": {"login": "manager"},
            "sender": {"login": "manager"},
        }
        if action == "submitted":
            event["review"] = dict(self.review, id=42)
        with patch.object(cards, "datetime", FixedClock):
            card, _ = events.event_card(event, "pull_request_review" if action == "submitted" else "pull_request",
                                        json.loads(USER_MAP), "manager")
        return card.render("personal", card.targets)

    def assert_inline_fields(self, payload, event, time_name, time_value):
        self.assertEqual(payload["embeds"][0]["fields"][:2], [
            {"name": "이벤트", "value": event, "inline": True},
            {"name": time_name, "value": time_value, "inline": True},
        ])

    def test_pr_open_date_boundary_and_existing_payload(self):
        payload = self.sent_payload("opened")
        self.assertEqual(payload["content"], f"<@{DISCORD_ID}> 새로운 PR이 등록되었습니다.")
        self.assert_inline_fields(payload, "신규 PR", "발생 일시", "2026-12-13 23:59:59 KST")
        self.assertEqual(payload["allowed_mentions"], {"parse": [], "users": [DISCORD_ID]})
        self.assertEqual(payload["embeds"][0]["title"], "PR #7 | Improve notifications")
        self.assertEqual(payload["embeds"][0]["url"], self.pr["html_url"])

        self.pr["created_at"] = "2026-12-13T15:00:00Z"
        self.assert_inline_fields(self.sent_payload("opened"),
                                  "신규 PR", "발생 일시", "2026-12-14 00:00:00 KST")

    def test_pr_merge_uses_merged_timestamp_at_year_boundary(self):
        payload = self.sent_payload("closed")
        self.assertEqual(payload["content"], f"<@{self.author_id}> PR이 정상적으로 병합되었습니다.")
        self.assert_inline_fields(payload, "병합 완료", "발생 일시", "2027-01-01 00:00:00 KST")

    def test_each_review_state_uses_submission_timestamp(self):
        states = {
            "approved": ("리뷰 승인", "PR 리뷰가 승인되었습니다."),
            "changes_requested": ("수정 요청", "PR 수정이 요청되었습니다."),
            "commented": ("리뷰 코멘트", "PR 리뷰 코멘트가 등록되었습니다."),
        }
        for state, (event, message) in states.items():
            with self.subTest(state=state):
                self.review["state"] = state
                payload = self.sent_payload("submitted")
                self.assertEqual(payload["content"], f"<@{self.author_id}> {message}")
                self.assert_inline_fields(payload, event, "발생 일시", "2026-12-14 09:07:00 KST")
                embed = payload["embeds"][0]
                self.assertEqual(embed["url"], self.review["html_url"])
                body = next(field["value"] for field in embed["fields"] if field["name"] == "본문")
                self.assertEqual(body, self.review["body"])

    def test_actions_without_event_timestamp_use_labeled_send_time(self):
        actions = {
            "ready_for_review": ("검토 준비 완료", "PR 검토가 필요합니다."),
            "assigned": ("담당자 배정", "PR 담당자로 배정되었습니다."),
            "review_requested": ("리뷰 요청", "PR 코드 리뷰가 요청되었습니다."),
        }
        for action, (event, message) in actions.items():
            with self.subTest(action=action):
                payload = self.sent_payload(action)
                self.assertEqual(payload["content"], f"<@{DISCORD_ID}> {message}")
                self.assert_inline_fields(payload, event, "알림 전송 시각", "2026-12-14 09:09:00 KST")

    def test_missing_or_invalid_event_timestamp_uses_labeled_send_time(self):
        del self.pr["merged_at"]
        self.assert_inline_fields(self.sent_payload("closed"),
                                  "병합 완료", "알림 전송 시각", "2026-12-14 09:09:00 KST")
        for timestamp in (None, "", "invalid", "2026-12-14T00:07:00", 1234):
            with self.subTest(timestamp=timestamp):
                self.review["submitted_at"] = timestamp
                self.assert_inline_fields(self.sent_payload("submitted"),
                                          "리뷰 승인", "알림 전송 시각", "2026-12-14 09:09:00 KST")
