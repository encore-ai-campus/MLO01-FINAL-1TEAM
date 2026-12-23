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


class DiscordCommentNotificationTest(unittest.TestCase):
    def setUp(self):
        self.comment = {
            "id": 42,
            "user": {"type": "User", "login": "author"},
            "author_association": "MEMBER",
            "body": "Please review @manager",
            "html_url": "https://github.com/example/project/pull/7#issuecomment-42",
        }
        self.event = {"issue": {"number": 7, "pull_request": {}}, "comment": self.comment}
        self.pr = {
            "html_url": "https://github.com/example/project/pull/7", "title": "Improve notifications",
            "user": {"login": "author"},
            "head": {"ref": "fix/notifications", "repo": {"full_name": REPO}},
            "base": {"ref": "dev"},
        }

    def sent_payload(self):
        self.event.update(repository={"full_name": REPO, "private": False, "visibility": "public"}, action="created")
        with patch.object(cards, "datetime", FixedClock), patch.object(events, "github", return_value=self.pr):
            result = events.event_card(self.event, "issue_comment", json.loads(USER_MAP), "manager")
        if not result:
            return None
        card, context = result
        self.assertEqual(context, "PR #7, comment_id=42")
        payload = card.render("personal", card.targets)
        self.assertEqual(payload["content"], f"<@{DISCORD_ID}> PR에 새로운 댓글이 등록되었습니다.")
        self.assertEqual(payload["embeds"][0]["fields"][0], {
            "name": "이벤트", "value": "PR 일반 댓글", "inline": True,
        })
        return payload

    def assert_time_field(self, payload, name, value):
        self.assertEqual(payload["embeds"][0]["fields"][1], {
            "name": name, "value": value, "inline": True,
        })

    def test_creation_timestamp_and_existing_payload(self):
        self.comment["created_at"] = "2026-12-13T15:00:00Z"
        self.comment["updated_at"] = "2026-12-14T00:08:00Z"
        payload = self.sent_payload()
        self.assert_time_field(payload, "발생 일시", "2026-12-14 00:00:00 KST")
        self.assertEqual(payload["allowed_mentions"], {"parse": [], "users": [DISCORD_ID]})
        self.assertEqual(payload["embeds"][0]["title"], "PR #7 | Improve notifications")
        self.assertEqual(payload["embeds"][0]["url"], self.comment["html_url"])
        self.assertEqual(payload["embeds"][0]["fields"][-2]["value"], self.comment["body"].replace("@", "＠"))

    def test_kst_conversion_at_calendar_boundaries(self):
        cases = [
            ("2026-12-13T14:59:59Z", "2026-12-13 23:59:59"),
            ("2026-12-31T15:00:00Z", "2027-01-01 00:00:00"),
            ("2026-12-13T19:07:00.347-05:00", "2026-12-14 09:07:00"),
            ("2026-12-14T11:37:00+11:30", "2026-12-14 09:07:00"),
        ]
        for timestamp, expected in cases:
            with self.subTest(timestamp=timestamp):
                self.comment["created_at"] = timestamp
                self.assert_time_field(self.sent_payload(), "발생 일시", f"{expected} KST")

    def test_unknown_event_time_uses_labeled_send_time(self):
        for timestamp in (None, "", "invalid", "2026-12-14T00:07:00", 1234):
            with self.subTest(timestamp=timestamp):
                self.comment["created_at"] = timestamp
                self.assert_time_field(self.sent_payload(), "알림 전송 시각", "2026-12-14 09:09:00 KST")
        del self.comment["created_at"]
        self.assert_time_field(self.sent_payload(), "알림 전송 시각", "2026-12-14 09:09:00 KST")

    def test_bot_comment_sends_no_notification(self):
        self.comment["user"]["type"] = "Bot"
        self.assertIsNone(self.sent_payload())
