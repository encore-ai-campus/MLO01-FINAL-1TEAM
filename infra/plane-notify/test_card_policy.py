"""Synthetic data only. Never read server settings or contact a live webhook."""
import io
import json
import os
import struct
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import relay
from test_recipients import CFG, DESTS, ENV, SECOND, mention, metadata
from test_relay import ARCHIVE, COMMENT, ISSUE, OTHER, PERSONAL, PROJECT, U, USER, WS, event


def values(card):
    return {f["name"]: f["value"] for f in card["fields"]}


def preview(card):
    return "".join(f["value"] for f in card["fields"] if f["name"].split(" · ")[0] in ("댓글", "본문"))


class CardPolicy(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.q = relay.Queue(str(Path(tmp.name) / "events.sqlite"))
        self.cfg = replace(CFG, archive_details=True, archive_channel=DESTS[ARCHIVE],
                           project_name="협업 프로젝트", long_comments=True)
        self.item = dict(id=ISSUE, workspace=WS, project=PROJECT, name="검토할 업무", created_by=OTHER,
                         state=WS, assignees=[USER], priority="high", sequence_id=204,
                         description_html="<p>제안 본문</p>")
        self.data = dict(id=COMMENT, workspace=WS, project=PROJECT, issue=ISSUE, actor=WS,
                         comment_html="<p>검토 의견</p>")
        self.active = [USER, OTHER, WS]
        self.sent = []
        self.allow = True
        self.check = self.start(patch.object(relay, "audience_allowed", side_effect=lambda *_: self.allow))
        self.start(patch.object(relay, "project_read", self.read))
        self.start(patch.object(relay, "exchange", side_effect=metadata))

    def start(self, mock):
        self.addCleanup(mock.stop)
        return mock.start()

    def read(self, cfg, path):
        if path == "project-members-lite/":
            return [{"id": uid, "is_active": True} for uid in self.active]
        if path == f"work-items/{ISSUE}/":
            return self.item
        if path == f"work-items/{ISSUE}/comments/{self.data['id']}/":
            return self.data
        self.fail("Unexpected read")

    def enqueue(self, ticket=False):
        raw = event() if ticket else event("issue_comment", **self.data)
        ev = relay.normalize(raw, self.cfg)
        self.assertTrue(self.q.enqueue(ev))
        self.assertFalse(self.q.enqueue(ev))
        self.assertTrue(self.q.route_one(self.cfg, DESTS))
        return ev

    def drain(self):
        def record(hook, msg):
            self.sent.append((hook, msg))
            return "SENT", U, 0
        while self.q.send_one(self.cfg, DESTS, record):
            pass

    def card(self, dest):
        return dict(self.sent)[dest]["embeds"][0]

    def states(self):
        with self.q.db() as db:
            return dict(db.execute("SELECT channel,state FROM deliveries"))

    def retry_once(self):
        self.assertTrue(self.q.send_one(self.cfg, DESTS, lambda *_: ("RETRY", "", 0)))
        self.q = relay.Queue(self.q.path)

    def test_summary_checks_archive_before_first_post(self):
        self.cfg = replace(self.cfg, archive_details=False, routes={})
        self.enqueue()
        with patch.object(relay, "discord_channel", return_value=DESTS[PERSONAL]):
            self.drain()
        self.assertEqual(self.sent, [])
        self.assertEqual(self.states(), {DESTS[ARCHIVE]: "HELD"})

    def test_no_api_key_archive_lookup_failure_on_retry(self):
        self.cfg = replace(self.cfg, api_key="", routes={})
        self.enqueue()
        self.retry_once()
        with patch.object(relay, "discord_channel", side_effect=TimeoutError()):
            self.drain()
        self.assertEqual(self.sent, [])
        self.assertEqual(self.states(), {DESTS[ARCHIVE]: "RETRY"})

    def test_page_checks_channel_on_retry(self):
        self.cfg = replace(self.cfg, page_webhook=True)
        page = relay.normalize(event("page.created", access=0), self.cfg)
        self.assertTrue(self.q.enqueue(page))
        self.q.route_one(self.cfg, DESTS)
        self.retry_once()
        with patch.object(relay, "discord_channel", return_value=DESTS[PERSONAL]):
            self.drain()
        self.assertEqual(self.sent, [])
        self.assertEqual(self.states(), {DESTS[ARCHIVE]: "HELD"})

    def test_owner_summary_membership_revoked_other_still_receives(self):
        self.cfg = replace(self.cfg, personal_details=False, archive_details=False)
        self.item["assignees"] = [USER, OTHER]
        self.enqueue()
        self.active.remove(USER)
        self.drain()
        self.assertCountEqual([h for h, _ in self.sent], [ARCHIVE, SECOND])
        self.assertEqual(self.states()[DESTS[PERSONAL]], "HELD")

    def test_owner_summary_inactive_on_retry(self):
        self.cfg = replace(self.cfg, personal_details=False)
        self.enqueue()
        self.q.send_one(self.cfg, DESTS, lambda *_: ("SENT", U, 0))
        self.retry_once()
        with patch.object(relay, "project_read", side_effect=lambda c, p: (
                [{"member": {"id": USER, "is_active": False}}] if p == "project-members-lite/" else self.read(c, p))):
            self.drain()
        self.assertEqual(self.sent, [])
        self.assertEqual(self.states(), {DESTS[ARCHIVE]: "SENT", DESTS[PERSONAL]: "HELD"})

    def test_summary_timeout_deferred(self):
        self.cfg = replace(self.cfg, personal_details=False)
        self.enqueue()
        with patch.object(relay, "mention_directory", side_effect=TimeoutError()):
            self.drain()
        self.assertEqual([h for h, _ in self.sent], [ARCHIVE])
        self.assertEqual(self.states()[DESTS[PERSONAL]], "RETRY")

    def ticket_without_author(self, creator, include=False):
        self.cfg = replace(self.cfg, include_self=include, personal_details=False, archive_details=False)
        self.item["created_by"] = creator
        self.item["assignees"] = [USER, OTHER]
        ev = relay.normalize(event(creator=None, created_by=None, actor=None), self.cfg)
        self.assertTrue(self.q.enqueue(ev))
        self.assertFalse(self.q.enqueue(ev))
        self.q.route_one(self.cfg, DESTS)

    def test_ticket_missing_actor_excludes_source_creator(self):
        self.ticket_without_author(USER)
        self.drain()
        self.assertCountEqual([h for h, _ in self.sent], [ARCHIVE, SECOND])

    def test_unknown_ticket_creator_held(self):
        self.ticket_without_author(None)
        self.drain()
        self.assertEqual([h for h, _ in self.sent], [ARCHIVE])
        self.assertEqual(self.states(), {DESTS[ARCHIVE]: "SENT", DESTS[PERSONAL]: "HELD", DESTS[SECOND]: "HELD"})

    def test_ticket_explicit_include_self(self):
        self.ticket_without_author(USER, include=True)
        self.drain()
        self.assertCountEqual([h for h, _ in self.sent], [ARCHIVE, PERSONAL, SECOND])

    def test_ticket_rechecks_missing_creator_on_retry(self):
        self.ticket_without_author(WS)
        self.q.send_one(self.cfg, DESTS, lambda *_: ("SENT", U, 0))
        self.retry_once()
        self.item.pop("created_by")
        self.drain()
        self.assertEqual(self.sent, [])
        self.assertEqual(self.states(), {DESTS[ARCHIVE]: "SENT", DESTS[PERSONAL]: "HELD", DESTS[SECOND]: "HELD"})

    def test_new_ticket_and_metadata_order(self):
        self.enqueue(ticket=True)
        self.drain()
        card = self.card(ARCHIVE)
        self.assertEqual(card["title"], "TEST-204 | 신규 업무 · 검토할 업무")
        self.assertEqual(list(values(card)), ["이벤트", "발생 일시", "이벤트 발생자", "업무 작성자", "담당자",
                                              "프로젝트", "상태", "우선순위", "본문", "원문"])
        self.assertEqual(preview(card), "제안 본문")
        self.assertNotIn("#comment-", card["url"])
        self.assertEqual(card["color"], 0x2ECC71)
        self.assertEqual(self.check.call_count, 2)

    def test_hermes_events_do_not_enter_relay(self):
        for key in ("assignees", "state"):
            for name in ("issue", "workitem.updated", "workitem.created"):
                self.assertIsNone(relay.normalize(event(name, action="updated", **{key: OTHER}), self.cfg))
        self.assertIsNone(relay.normalize(event(), replace(self.cfg, ticket_mode="off")))

    def test_unknown_or_revoked_read_access(self):
        self.allow = False
        self.enqueue()
        self.drain()
        self.assertEqual([h for h, _ in self.sent], [ARCHIVE])
        self.assertEqual(list(values(self.card(ARCHIVE))), ["이벤트", "발생 일시", "원문"])
        with self.q.db() as db:
            self.assertEqual(db.execute("SELECT state FROM deliveries WHERE channel=?",
                                        (DESTS[PERSONAL],)).fetchone(), ("HELD",))

    def test_archive_explicit_channel_binding(self):
        self.cfg = replace(self.cfg, archive_channel="")
        self.enqueue()
        self.drain()
        self.assertEqual(preview(self.card(ARCHIVE)), "")
        self.assertTrue(preview(self.card(PERSONAL)))

    def test_archive_wrong_binding_cannot_send_even_summary(self):
        self.cfg = replace(self.cfg, archive_channel=DESTS[PERSONAL])
        self.enqueue()
        self.drain()
        self.assertEqual(self.states()[DESTS[ARCHIVE]], "HELD")
        self.assertEqual([hook for hook, _ in self.sent], [PERSONAL])

    def test_hide_existence_even_in_minimum_mode(self):
        self.cfg = replace(self.cfg, archive_details=False, personal_details=False)
        self.enqueue()
        self.item["is_private"] = True
        self.drain()
        self.assertEqual(set(self.states().values()), {"HELD"})
        self.assertFalse(self.sent)

    def test_restricted_comment_after_route(self):
        self.enqueue()
        self.data.update(access="PRIVATE")
        self.drain()
        self.assertFalse(self.sent)

    def test_project_membership_lite_contract(self):
        data = dict(results=[dict(id=USER, is_active=True, is_bot=False),
                             dict(id=OTHER, is_active=False, is_bot=False)],
                    total_results=2, total_pages=1, next_page_results=False)
        with patch.object(relay, "project_read", return_value=data) as get:
            self.assertEqual(relay.mention_directory(self.cfg)[0], {USER})
            get.assert_called_once_with(self.cfg, "project-members-lite/")
            for bad in (dict(total_pages=2), dict(total_results=3), dict(next_page_results=True)):
                with patch.dict(data, bad), self.assertRaises(ValueError):
                    relay.mention_directory(self.cfg)

    def test_operating_limits_and_fields(self):
        self.cfg = replace(self.cfg, archive_comment_limit=2000, personal_comment_limit=3200)
        self.item.update(start_date="2026-12-23", target_date="2026-12-30")
        self.data.update(access="INTERNAL", comment_html=mention(USER)+"<p>"+"한🌕"*1400+"</p>")
        self.enqueue()
        self.drain()
        self.assertEqual(len(self.sent), 2)
        for hook, limit in ((ARCHIVE,2000),(PERSONAL,3200)):
            c = self.card(hook)
            f = values(c)
            self.assertEqual((f["시작일"], f["마감일"]), ("2026-12-23","2026-12-30"))
            self.assertEqual(f["댓글 작성자"], "셋")
            self.assertIn(f["이벤트"], c["title"])
            self.assertEqual(f.get("멘션 대상"), "하나" if hook == PERSONAL else None)
            self.assertLessEqual(relay.units(preview(c)), limit)
            self.assertTrue(preview(c).endswith("…"))
            self.assertIn("전체 확인", f["원문"])
            self.assertTrue(all(relay.units(x["value"])<=1024 for x in c["fields"]))
            self.assertLessEqual(len(c["fields"]), 25)
            self.assertLessEqual(relay.units(c["title"] + c["footer"]["text"])+sum(
                relay.units(x["value"]+x["name"]) for x in c["fields"]), 6000)

    def test_limit_boundaries(self):
        for limit, kind, users in ((2000,"comment",[]),(3200,"comment",[U]),(1000,"ticket",[])):
            cfg=replace(self.cfg,archive_comment_limit=2000,personal_comment_limit=3200,ticket_body_limit=1000)
            ev=relay.normalize(event("issue_comment", **self.data) if kind=="comment" else event(),cfg)
            for diff in (-1,0,1):
                text="가"*(limit+diff-2)+"🌕"
                card=relay.detail_embed(cfg,ev,users,{"body":text},{"comment":text})["embeds"][0]
                self.assertEqual(preview(card), text if diff<=0 else "가"*(limit-1)+"…")

    def test_caps_require_valid_environment(self):
        import configure
        saved = dict(PLANE_ARCHIVE_COMMENT_LIMIT="2000", PLANE_PERSONAL_COMMENT_LIMIT="3100",
                     PLANE_TICKET_BODY_LIMIT="1000", PLANE_ARCHIVE_CHANNEL_ID=DESTS[ARCHIVE])
        with patch.dict(os.environ, ENV, clear=True):
            self.assertTrue(saved.items() <= configure.delivery_policy(saved).items())
            with self.assertRaises(SystemExit):
                configure.delivery_policy(dict(saved, PLANE_PERSONAL_COMMENT_LIMIT="3201"))
        for key, maximum in (("PLANE_ARCHIVE_COMMENT_LIMIT",2000),("PLANE_PERSONAL_COMMENT_LIMIT",3200),
                             ("PLANE_TICKET_BODY_LIMIT",1000)):
            for bad in ("-1","0",str(maximum+1),"3.5",""):
                with patch.dict(os.environ,{**ENV,key:bad},clear=True),self.assertRaises(ValueError):
                    relay.Config.from_env()
        with patch.dict(os.environ,{**ENV,"PLANE_ARCHIVE_CHANNEL_ID":"plane-info"},clear=True),self.assertRaises(ValueError):
            relay.Config.from_env()

    def test_code_links_and_credential_labels(self):
        for label in ("인증 코드","연결 문자열","verification_code","ConnectionString","일회용 코드"):
            self.assertNotIn("SAMPLE",relay.comment_text(label+": SAMPLE"))
        text=relay.parse_comment("<p>설정 <code>test @둘</code></p><ol><li>항목</li></ol>")
        self.assertFalse(text.tokens)
        self.assertIn("test ＠둘",relay.comment_text("".join(text.parts)))
        self.assertIn("1. 항목",relay.comment_text("".join(text.parts)))

    def test_archive_opt_in_is_independent(self):
        self.cfg = replace(self.cfg, archive_details=False)
        self.enqueue()
        self.drain()
        self.assertNotIn("검토", json.dumps(self.card(ARCHIVE), ensure_ascii=False))
        self.assertEqual(preview(self.card(PERSONAL)), "검토 의견")
        self.assertEqual(self.check.call_count, 1)

    def test_private_and_missing_scope_never_disclose(self):
        for key, value in (("is_private", True), ("access", 1), ("workspace", None)):
            with self.subTest(key=key), patch.dict(self.item, {key: value}):
                current = relay.normalize(event(), self.cfg)
                msg = relay.archive_message(self.cfg, current, DESTS[ARCHIVE])
                self.assertNotIn("검토할 업무", json.dumps(msg, ensure_ascii=False))
        self.check.assert_not_called()

    def test_inactive_owner_after_routing(self):
        self.enqueue()
        self.active.remove(USER)
        self.drain()
        self.assertEqual([h for h, _ in self.sent], [ARCHIVE])

    def test_retry_rechecks_authority_and_does_not_repeat_archive(self):
        self.enqueue()
        for result in ("SENT", "RETRY"):
            self.q.send_one(self.cfg, DESTS, lambda *_: (result, "", 0))
        self.allow = False
        self.q = relay.Queue(self.q.path)
        self.drain()
        self.assertEqual(self.sent, [])
        self.assertEqual(self.check.call_count, 3)
        with self.q.db() as db:
            self.assertCountEqual(db.execute("SELECT state,attempts FROM deliveries").fetchall(),
                                  [("SENT", 1), ("HELD", 2)])

    def test_archive_retry_falls_back_to_summary(self):
        self.enqueue()
        self.q.send_one(self.cfg, DESTS, lambda *_: ("RETRY", "", 0))
        self.allow = False
        self.drain()
        self.assertEqual(preview(self.card(ARCHIVE)), "")

    def test_multiple_mentions_distinct_comments_and_replay(self):
        self.data["comment_html"] = mention(USER) + mention(OTHER) * 2 + mention(WS) + " @둘 @here @everyone"
        self.item["assignees"] = [WS, USER]
        for cid in (COMMENT, OTHER):
            self.data["id"] = cid
            ev = self.enqueue()
            self.drain()
            self.q = relay.Queue(self.q.path)
            self.assertFalse(self.q.enqueue(ev))
            self.assertFalse(self.q.route_one(self.cfg, DESTS))
        self.assertCountEqual([h for h, _ in self.sent], [ARCHIVE, PERSONAL, SECOND] * 2)
        for hook, msg in self.sent:
            ids = [] if hook == ARCHIVE else [next(uid for h, uid in CFG.routes.values() if h == hook)]
            self.assertEqual(msg["allowed_mentions"], {"parse": [], "roles": [], "users": ids})
            self.assertEqual(msg["content"], f"<@{ids[0]}>" if ids else "")
            self.assertNotIn("@", json.dumps(msg["embeds"]))

    def test_preview_limits_and_full_title(self):
        for personal, limit in ((False, 200), (True, 3200)):
            for offset in (-1, 0, 1):
                with self.subTest(limit=limit, offset=offset):
                    text = "한" * (limit + offset - 2) + "🌕"
                    title = "긴 제목🌕" * 70
                    ev = relay.normalize(event("issue_comment", **self.data), self.cfg)
                    msg = relay.detail_embed(self.cfg, ev, [U] if personal else [], {"name": title}, {"comment": text})
                    card = msg["embeds"][0]
                    self.assertEqual(card["description"], title)
                    self.assertEqual(preview(card), text if offset <= 0 else "한" * (limit - 1) + "…")
                    self.assertEqual("전체 확인" in values(card)["원문"], offset > 0)
                    self.assertTrue(all(0 < relay.units(f["value"]) <= 1024 for f in card["fields"]))
                    self.assertLessEqual(relay.units(card["title"] + card["description"] + card["footer"]["text"]) +
                                         sum(relay.units(f["name"] + f["value"]) for f in card["fields"]), 6000)

    def test_korean_credential_labels_before_clipping(self):
        for key in ("비밀 번호", "토 큰", "인증 키", "인증-키", "API 키", "개인 키", "인증 헤더",
                    "패스워드", "웹훅 주소", "비밀_키", "액세스 키", "비밀\u200b번호", "인증\n키"):
            for sep in (": ", "＝", " → ", " | ", ":\n", "\t"):
                with self.subTest(key=key, sep=sep):
                    value = key + sep + "SAMPLEONLY"
                    self.assertNotIn("SAMP", relay.safe_text(value, len(key + sep) + 5))
                    self.assertNotIn("SAMP", relay.comment_text(value))

    def test_encryption_key_redacts_whole_field_before_clipping(self):
        for label in ("암호화 키", "암호화키", "암호화_키", "암호화-키", "암호화 · 키",
                      "암 호 화\n키", "암호화\u200b키", "암호화：키"):
            for sep in (": ", "＝", " → ", " | ", ":\n", "\t"):
                text = label + sep + "SAMPLEONLY"
                for ticket in (True, False):
                    ev = relay.normalize(event() if ticket else event("issue_comment", **self.data), self.cfg)
                    for users in ([], [U]):
                        with self.subTest(label=label, sep=sep, ticket=ticket, personal=bool(users)):
                            msg = relay.detail_embed(self.cfg, ev, users, {"name": text, "body": text},
                                                    {"comment": text})
                            card = msg["embeds"][0]
                            self.assertTrue(card["title"].endswith("〔민감정보 비공개〕"))
                            self.assertEqual(preview(card), "〔민감정보 비공개〕")
                            self.assertNotIn("SAMPLE", str(msg))
        # A label beyond the title/preview cut still suppresses the complete field.
        late = "가" * 3300 + " 암호화 키: SAMPLEONLY"
        self.assertEqual(relay.safe_text(late, 80), "〔민감정보 비공개〕")
        self.assertEqual(relay.comment_text(late), "〔민감정보 비공개〕")

    def test_encryption_prose_and_split_html(self):
        prose = "암호화 처리 일정 검토"
        self.assertEqual(relay.safe_text(prose), prose)
        self.assertEqual(relay.comment_text(prose), prose)
        self.item["name"] = prose
        self.data["comment_html"] = "<p>암호화<strong> 키</strong> : SAMPLEONLY</p>"
        self.enqueue()
        self.drain()
        for dest in (ARCHIVE, PERSONAL):
            self.assertIn(prose, self.card(dest)["title"])
            self.assertEqual(preview(self.card(dest)), "〔민감정보 비공개〕")

    def test_korean_credential_split_html_all_audiences(self):
        self.item["name"] = "비밀 번호 : SAMPLEONLY"
        self.data["comment_html"] = "<p>인증<strong> 키</strong> = SAMPLEONLY</p>"
        self.enqueue()
        self.drain()
        for dest in (ARCHIVE, PERSONAL):
            card = self.card(dest)
            self.assertNotIn("SAMP", json.dumps(card))
            self.assertIn("비공개", preview(card))
            self.assertTrue(card["url"].endswith("#comment-" + COMMENT))

    def test_sensitive_ticket_preview_before_public_and_private_cutoff(self):
        self.item["description_html"] = "<p>" + "가" * 186 + " API 키 : SAMPLEONLY</p>"
        self.enqueue(ticket=True)
        self.drain()
        for dest in (ARCHIVE, PERSONAL):
            self.assertNotIn("SAMP", preview(self.card(dest)))
            self.assertIn("비공개", preview(self.card(dest)))

    def test_continuation_numbering_and_sender(self):
        self.data["comment_html"] = "<p>" + "가" * 3198 + "🌕</p>"
        self.enqueue()
        self.drain()
        card = self.card(PERSONAL)
        self.assertEqual([f["name"] for f in card["fields"][-5:]],
                         ["댓글", "댓글 · 2", "댓글 · 3", "댓글 · 4", "원문"])
        self.assertEqual(preview(card), "가" * 3198 + "🌕")
        self.assertNotIn("author", card)
        self.assertEqual(len(self.sent), 2)

    def test_private_data_not_in_message_logs_or_database(self):
        for label in ("api_key", "Token", "DB_PASSWORD", "Authorization", "Bearer", "-----BEGIN PRIVATE KEY-----",
                      "비밀번호", "Cookie", "pass\nword", "ghp_", "webhook"):
            self.assertNotIn("sample-value", relay.comment_text(label + " sample-value"))
        self.item["name"] = "보안 " + self.cfg.api_key
        self.data["comment_html"] = "<p>API<strong>Key</strong>=sample-value</p>"
        self.enqueue()
        with self.assertLogs(relay.LOG, level="INFO") as logs:
            self.drain()
        with self.q.db() as db:
            evidence = json.dumps([m for _, m in self.sent] + logs.output + list(db.iterdump()), ensure_ascii=False)
        for word in ("sample-value", self.cfg.api_key, self.cfg.secret, PERSONAL, ARCHIVE, "comment_html"):
            self.assertNotIn(word, evidence)

    def test_neutralize_links_html_markdown_and_role_mentions(self):
        text = "https://bad.invalid/" + "z" * 6000
        self.data["comment_html"] = "<p>안내 🌕 [클릭](" + text + ") &lt;@&amp;123&gt; @here @everyone **강조**</p>"
        self.enqueue()
        self.drain()
        for hook in (ARCHIVE, PERSONAL):
            body = preview(self.card(hook))
            self.assertIn("안내 🌕", body)
            for forbidden in ("@", "bad.invalid", "](", "**", "<"):
                self.assertNotIn(forbidden, body)

    def test_icon_opt_in_and_unknown_archive_mode(self):
        icon = "https://cdn.discordapp.com/icons/" + U + "/" + "a" * 32 + ".png"
        with patch.dict(os.environ, ENV, clear=True):
            cfg = relay.Config.from_env()
            self.assertFalse(cfg.archive_details)
            ev = relay.normalize(event("issue_comment", **self.data), cfg)
            self.assertNotIn("avatar_url", relay.embed(cfg, ev))
            os.environ["PLANE_ICON_URL"] = icon
            msg = relay.embed(relay.Config.from_env(), ev)
            self.assertEqual(msg["avatar_url"], icon)
            self.assertEqual(msg["embeds"][0]["author"], {"name": "Plane", "icon_url": icon})
            for key, value in (("PLANE_ICON_URL", icon + "?x=abc"), ("PLANE_ARCHIVE_DETAILS", "yes")):
                with patch.dict(os.environ, {key: value}), self.assertRaises(ValueError):
                    relay.Config.from_env()


class AccessContract(unittest.TestCase):
    def test_scoped_decision_and_untrusted_peer(self):
        ev = relay.normalize(event(), CFG)
        with patch.object(relay.socket, "socket") as connect:
            peer = connect.return_value.__enter__.return_value
            peer.getsockopt.return_value = struct.pack("3i", 10, 0, 0)
            def check(**changes):
                def answer(*_):
                    scope = json.loads(peer.sendall.call_args.args[0])
                    self.assertEqual(scope["item"], ISSUE)
                    self.assertEqual(scope["recipients"], {USER: U})
                    self.assertNotIn(CFG.api_key, str(scope))
                    reply = dict(scope=scope, all_viewers_can_read=True, not_private=True, mapping_verified=True,
                                 valid_until=relay.time.monotonic()+1)
                    reply.update(changes)
                    return io.BytesIO(json.dumps(reply).encode())
                peer.makefile.side_effect = answer
                return relay.audience_allowed(CFG, ev, DESTS[PERSONAL], {USER: U})
            self.assertTrue(check())
            for expiry in (None,0,relay.time.monotonic()+60):
                self.assertFalse(check(valid_until=expiry))
            for key in ("all_viewers_can_read", "not_private", "mapping_verified", "scope"):
                self.assertFalse(check(**{key: False}))
            peer.getsockopt.return_value = struct.pack("3i", 10, 1000, 0)
            self.assertFalse(check())
            peer.connect.side_effect = OSError()
            self.assertFalse(check())
