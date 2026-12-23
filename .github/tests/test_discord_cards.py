"""Offline contracts shared by PR, Issue, review, CI and deployment cards."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import discord_cards as cards
import discord_events as events
import discord_deployment as deployment
sys.path.pop(0)

REPO = {"full_name": deployment.REPO, "private": False, "visibility": "public"}
URL = "https://github.com/" + deployment.REPO
MANAGER, WRITER, REVIEWER = "gururr-lab", "rlaskaehd", "hansolsmart"
USERS = {key: {"discord_id": str(100000000000000000 + n)}
         for n, key in enumerate((MANAGER, WRITER, REVIEWER))}
STAMP = "2026-12-23T15:00:01Z"
KST = "2026-12-24 00:00:01 KST"
PR = {"user": {"login": WRITER}, "number": 77, "title": "검색 품질 개선",
      "head": {"ref": "feature/search", "repo": REPO}, "base": {"ref": "dev"},
      "body": "검색 내용", "html_url": URL + "/pull/77", "created_at": STAMP,
      "requested_reviewers": [{"login": REVIEWER}], "assignees": [{"login": WRITER}]}
RUN = {"id": 81, "run_number": 32, "run_attempt": 2, "name": "WEB CI",
       "path": ".github/workflows/web-ci.yml", "status": "completed", "event": "push",
       "head_branch": "dev", "head_sha": "b" * 40, "conclusion": "success",
       "triggering_actor": {"login": WRITER}, "requester": WRITER,
       "repository": REPO, "head_repository": REPO, "run_started_at": "2026-12-23T14:58:00Z"}


def pr_card(action="opened", kind="pull_request", **values):
    event = dict(repository=REPO, action=action, sender={"login": MANAGER}, pull_request=PR)
    event.update(values)
    result = events.event_card(event, kind, USERS, MANAGER)
    return result[0] if result else None


def comment(body):
    return {"user": {"login": REVIEWER, "type": "User"}, "body": body, "id": 123,
            "created_at": STAMP, "author_association": "COLLABORATOR",
            "html_url": URL + "/pull/77#discussion_r123"}


def parts(embed, prefix):
    return "".join(f["value"] for f in embed["fields"] if f["name"].startswith(prefix))


class CardTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("offline only")))
        self.enterContext(patch.dict(os.environ, {"DISCORD_CHANNEL_ROUTING": "enabled"}, clear=True))
        self.card = pr_card()

    def test_archive_acl_and_source_visibility(self):
        public = self.card.render("archive")
        self.assertNotIn("검색", str(public))
        self.assertEqual(public["embeds"][0]["url"], PR["html_url"])
        self.assertEqual(public["allowed_mentions"], {"parse": [], "users": []})
        with patch.object(cards, "VERIFIED_ARCHIVES", {(deployment.REPO, "archive")}):
            self.assertIn("검색 내용", str(self.card.render("archive")))
            self.assertNotIn("검색", str(self.card.render("another")))
            for repo in (dict(REPO, private=True), dict(REPO, visibility="internal"), {"full_name": deployment.REPO}):
                card = pr_card(repository=repo)
                for msg in (card.render("archive"), card.render("private", card.targets)):
                    self.assertNotIn("검색", str(msg))
                    self.assertNotIn(PR["html_url"], str(msg))

    def test_field_order_source_and_brand(self):
        msg = self.card.render("private", self.card.targets)
        self.assertEqual(msg["username"], "GitHub Notification")
        embed, = msg["embeds"]
        self.assertEqual(embed["footer"]["text"], "업무톡 | GitHub Notifications")
        self.assertEqual(embed["author"]["icon_url"], msg["avatar_url"])
        self.assertEqual([f["name"] for f in embed["fields"]],
                         ["이벤트", "발생 일시", "저장소", "작성자", "이벤트 발생자", "담당자", "리뷰 요청 대상",
                          "알림 대상", "현재 상태", "소스 브랜치", "대상 브랜치", "본문", "원문"])
        self.assertTrue(all(f["inline"] for f in embed["fields"][:-2]))
        self.assertEqual(embed["fields"][1]["value"], KST)
        self.assertIn(PR["html_url"], embed["fields"][-1]["value"])

    def test_boundary_lengths_and_full_title(self):
        with patch.object(cards, "VERIFIED_ARCHIVES", {(deployment.REPO, "archive")}):
            for n, recipients in [(200, ()), (3200, self.card.targets)]:
                for size in (n-1, n, n+1, 8000):
                    with self.subTest(limit=n, size=size):
                        card = replace(self.card, title="제" * 256, body="한" * size)
                        embed, = card.render("archive", recipients)["embeds"]
                        self.assertEqual(embed["title"], "PR #77")
                        self.assertEqual(embed["description"], card.title)
                        self.assertLessEqual(len(embed["fields"]), 25)
                        self.assertTrue(all(0 < cards.units(f["value"]) <= 1024 for f in embed["fields"]))
                        self.assertEqual(parts(embed, "본문"), card.body if size <= n else "한" * (n-1) + "…")
                        self.assertEqual("전체 글 확인" in parts(embed, "원문"), size > n)

    def test_emoji_markdown_multiline_and_limits(self):
        text = "1. 검증 👩‍💻\r\n\r\n2. 다음 항목\n" + "🙂" * 4000
        card = replace(self.card, body=text, title="가" * 500,
                       fields=tuple(("정보", "나" * 256) for _ in range(12)))
        embed, = card.render("private", card.targets)["embeds"]
        body = parts(embed, "본문")
        self.assertTrue(body.startswith("1. 검증 👩‍💻\n\n2. 다음 항목\n"))
        self.assertTrue(body.endswith("…"))
        self.assertLessEqual(cards.units(body), 3200)
        self.assertLessEqual(sum(cards.units(f["name"] + f["value"]) for f in embed["fields"]) +
                             cards.units(embed["title"] + embed["description"] + embed["footer"]["text"] +
                                         embed["author"]["name"]), 6000)

    def test_unsafe_data_never_creates_mentions_or_links(self):
        body = ('@everyone @here <@123> <@&123> <#321> **임의**\n[클릭](https://invalid.example/' +
                "a" * 8000 + ")\nAuthorization: Bearer dontshow\n" +
                '{"password": "dontshow"}\n-----BEGIN PRIVATE KEY-----\ndontshow\n-----END PRIVATE KEY-----\n' +
                "ghp_" + "dontshow" * 5 + "\npostgres://user:dontshow@invalid.example/")
        card = replace(self.card, body=body, title="token=dontshow", url=PR["html_url"] + "?token=dontshow")
        msg = card.render("private", card.targets)
        embed = msg["embeds"][0]
        self.assertNotIn("url", embed)
        for value in ("@everyone", "@here", "<@", "<#", "dontshow", "invalid.example", "**임의**"):
            self.assertNotIn(value, str(embed))
        self.assertEqual(msg["content"].count("<@"), 1)
        self.assertEqual(msg["allowed_mentions"]["users"], list(self.card.targets))

    def test_korean_credential_variants_and_ordinary_prose(self):
        for key in ("비밀번호", "비밀 번호", "비밀_번호", "토큰", "토 큰", "인증키", "인증-키", "인증 키"):
            for delimiter in (": ", " = ", "：", "\t＝\t", " → ", " | ", " - ", "\t", "  ", ":\n  "):
                with self.subTest(key=key, delimiter=delimiter):
                    value = cards.safe(f"요청 내용\n{key}{delimiter}SAMPLE_ONLY\n확인 완료")
                    self.assertEqual(value, "요청 내용\n[비공개]\n확인 완료")
        for assignment in ('"인증 키": "SAMPLE_ONLY"', '**토큰**: SAMPLE_ONLY',
                           '비밀번호 값 = SAMPLE_ONLY', "비밀\u200b번호: 합성값"):
            self.assertIn("[비공개]", cards.safe(assignment))
            self.assertNotIn("SAMPLE", cards.safe(assignment))
            self.assertNotIn("합성값", cards.safe(assignment))
        prose = "비밀번호 재설정 안내\n\n1. 토큰 갱신을 확인합니다.\n2. 인증 키 발급 방법과 토큰의 만료 일시 🔑"
        for sentence in (prose, "비밀번호 8자 이상으로 설정하세요", "토큰 3개 발급", "인증키 API 문서"):
            self.assertEqual(cards.safe(sentence), sentence)

    def test_korean_credentials_before_preview_and_field_boundaries(self):
        with patch.object(cards, "VERIFIED_ARCHIVES", {(deployment.REPO, "archive")}):
            for key in ("비밀번호", "토큰", "인증 키"):
                for limit, ids in ((200, ()), (3200, self.card.targets)):
                    for kind in ("제목", "본문", "댓글"):
                        for edge in sorted({limit, 256, 1024, 2048, 3072}):
                            if edge > limit and kind != "제목":
                                continue
                            with self.subTest(key=key, limit=limit, kind=kind, edge=edge):
                                # If masked too late, a prefix of the synthetic value survives.
                                label = f"🔑 {key} : "
                                text = "가" * (edge - cards.units(label) - 4) + label + "SAMPLE_ONLY"
                                card = replace(self.card, title=text if kind == "제목" else "공개 제목",
                                               body=text if kind != "제목" else "", body_name=kind)
                                msg = card.render("archive" if not ids else "personal", ids)
                                self.assertNotIn("SAMP", json.dumps(msg, ensure_ascii=False))
                                embed, = msg["embeds"]
                                visible = (embed.get("description", embed["title"]) if kind == "제목"
                                           else parts(embed, kind))
                                if edge <= (1024 if kind == "제목" else limit):
                                    self.assertIn("[비공개]", visible)
                                self.assertEqual(msg["allowed_mentions"], {"parse": [], "users": list(ids)})
                                self.assertTrue(all(cards.units(f["value"]) <= 1024 for f in embed["fields"]))

    def test_issue_and_issue_comment(self):
        issue = {"number": 77, "user": {"login": WRITER}, "title": "오류", "html_url": URL + "/issues/77"}
        event = dict(action="opened", repository=REPO, issue=issue)
        card, _ = events.event_card(event, "issues", USERS, MANAGER)
        self.assertEqual((card.subject, card.event, card.color), ("Issue #77", "신규 Issue", 0x2ECC71))
        event.update(action="created", comment=dict(comment("확인"), html_url=issue["html_url"] + "#issuecomment-123"))
        card, _ = events.event_card(event, "issue_comment", USERS, MANAGER)
        self.assertEqual(card.targets, (USERS[WRITER]["discord_id"],))
        self.assertEqual(card.url, event["comment"]["html_url"])

    def test_lifecycle_colors_and_explicit_assignment(self):
        for action, name, color in [("opened", "신규 PR", 0x2ECC71), ("converted_to_draft", "Draft 전환", 0xE67E22),
                                    ("ready_for_review", "검토 준비 완료", 0xF1C40F),
                                    ("review_requested", "리뷰 요청", 0xF1C40F), ("closed", "PR 종료", 0x95A5A6)]:
            card = pr_card(action, requested_reviewer={"login": REVIEWER})
            self.assertEqual((card.event, card.color), (name, color))
        self.assertEqual(pr_card("closed", pull_request=dict(PR, merged=True)).color, 0x9B59B6)
        self.assertEqual(pr_card("assigned", assignee={"login": MANAGER}).targets, self.card.targets)

    def test_review_handoff_and_self_filter(self):
        for status, color in [("approved", 0x2ECC71), ("changes_requested", 0xE67E22), ("commented", 0x3498DB)]:
            review = dict(id=29, state=status, body="반영 내역", user={"login": MANAGER})
            card = pr_card("submitted", "pull_request_review", review=review)
            self.assertEqual(card.targets, (USERS[WRITER]["discord_id"],))
            self.assertEqual(card.color, color)
            review["user"] = {"login": WRITER}
            self.assertFalse(pr_card("submitted", "pull_request_review", review=review).targets)
        review["body"] = ""
        self.assertIsNone(pr_card("submitted", "pull_request_review", review=review))

    def test_inline_and_bot_filters(self):
        item = comment(f"@{REVIEWER} @{WRITER} @{WRITER} @{MANAGER}")
        card = pr_card("created", "pull_request_review_comment", comment=item)
        self.assertEqual(card.url, item["html_url"])
        self.assertEqual(card.color, 0x3498DB)
        self.assertEqual(card.targets, tuple(USERS[x]["discord_id"] for x in (WRITER, MANAGER)))
        item["body"] = "> @" + MANAGER + "\n" + chr(96) + "@" + MANAGER + chr(96)
        card = pr_card("created", "pull_request_review_comment", comment=item)
        self.assertEqual(card.targets, (USERS[WRITER]["discord_id"],))
        item["user"]["type"] = "Bot"
        self.assertIsNone(pr_card("created", "pull_request_review_comment", comment=item))

    def test_ci_result_is_not_deployment(self):
        for status, name, color in [("success", "CI 성공", 0x2ECC71), ("failure", "CI 실패", 0xE74C3C),
                                    ("cancelled", "CI 취소", 0x95A5A6)]:
            job = dict(name="build", conclusion=status, completed_at=STAMP, logs="hidden-log")
            with patch.object(events, "github", return_value={"jobs": [job]}) as api:
                card, _ = events.result_card(dict(RUN, conclusion=status), REPO, USERS, MANAGER)
                api.assert_called_once_with("/actions/runs/81/attempts/2/jobs?per_page=100&page=1")
            self.assertEqual((card.event, card.color), (name, color))
            self.assertEqual(dict(card.fields)["실패 단계"], "build" if status == "failure" else "")
            self.assertEqual(dict(card.fields)["실행 시간"], "2분 1초")
            self.assertNotIn("hidden-log", str(card))
            self.assertTrue(card.url.endswith("/81/attempts/2"))
        job.update(name="Publish reviewed WEB image / publish", conclusion="success")
        with patch.object(events, "pages", return_value=[job]):
            self.assertEqual(events.result_card(RUN, REPO, USERS, MANAGER)[0].event, "이미지 발행 완료")
            self.assertEqual(events.result_card(dict(RUN, event="pull_request"), REPO, USERS, MANAGER)[0].event, "CI 성공")
        for change in ({"path": ".github/workflows/monitoring-cd.yml"}, {"head_repository": {}}, {"event": "schedule"}):
            self.assertIsNone(events.result_card(dict(RUN, **change), REPO, USERS, MANAGER))

    def test_server_versus_preflight_and_approval(self):
        for kind, event in [("pending", "배포 승인 요청"), ("approved", "배포 승인 완료"),
                            ("rejected", "배포 승인 거부"), ("success", "실제 서버 배포 성공"), ("failure", "실제 서버 배포 실패")]:
            cfg = "monitoring-cd.yml" if kind in ("success", "failure") else "release-approval.yml"
            data = dict(kind=kind, detected=KST, reviewers=[REVIEWER], timestamp=STAMP)
            card = deployment.payload(dict(RUN, release_version="v1.2.3"), deployment.SOURCES[cfg], data, USERS)
            self.assertEqual(card.event, event)
            self.assertEqual(dict(card.fields)["릴리스 버전"], "v1.2.3")
        data["preflight"] = True
        self.assertEqual(deployment.payload(RUN, deployment.SOURCES[cfg], data, USERS).event, "배포 사전 검사 실패")

    def test_isolated_entrypoint_skips_foreign_repo_without_credentials(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "event.json"
            path.write_text(json.dumps({"repository": REPO}), encoding="utf-8")
            result = subprocess.run([sys.executable, "-I", "-B", str(ROOT / "scripts" / "discord_events.py")],
                                    env={**os.environ, "GITHUB_REPOSITORY": "other/repo", "GITHUB_EVENT_PATH": str(path)},
                                    capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
