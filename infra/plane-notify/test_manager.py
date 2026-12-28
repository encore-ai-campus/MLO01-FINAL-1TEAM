"""MLO01FINAL-204. Synthetic project, isolated files and loopback only."""
import json
import socket
import sqlite3
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

import configure
import discord_cards as cards
import relay
from relay import project_read as relay_original_read
import test_card_policy as policy
import test_shared as shared
from test_recipients import CFG, DESTS, mention
from test_relay import ARCHIVE, COMMENT, ISSUE, OTHER, PERSONAL, USER, WS, event


class Review(unittest.TestCase):
    # Share the synthetic fixture but do not count the original tests twice.
    setUp = policy.CardPolicy.setUp
    start = policy.CardPolicy.start
    read = policy.CardPolicy.read
    enqueue = policy.CardPolicy.enqueue
    drain = policy.CardPolicy.drain
    states = policy.CardPolicy.states
    card = policy.CardPolicy.card

    def test_internal_with_verified_audience(self):
        self.data.update(access="INTERNAL", comment_html=mention(USER)+"<p>내용</p>")
        self.item["target_date"] = "2026-12-30"
        self.enqueue()
        self.drain()
        archive, private = self.card(ARCHIVE), self.card(PERSONAL)
        self.assertEqual([archive["color"], private["color"]], [0x3498DB, 0x9B59B6])
        self.assertEqual(policy.values(private)["마감일"], "2026-12-30")
        self.assertIn("내용", policy.preview(private))
        self.assertEqual(policy.values(private)["이벤트"], "댓글 멘션")
        self.assertEqual(dict(self.sent)[ARCHIVE]["allowed_mentions"]["users"], [])

    def test_internal_is_not_a_grant(self):
        self.data.update(access="INTERNAL")
        self.allow = False
        self.enqueue()
        self.drain()
        self.assertEqual(self.states()[DESTS[PERSONAL]], "HELD")
        self.assertEqual(self.card(ARCHIVE)["title"], "TEST-204 | 신규 댓글")
        self.assertNotIn("검토", str(self.sent))

    def test_private_flags_still_win(self):
        for flags in (dict(is_private=True),dict(visibility="private"),dict(archived_at="date")):
            self.assertTrue(relay.restricted(dict(access="INTERNAL", **flags), comment=True))
        self.assertTrue(relay.restricted(dict(access="INTERNAL")))
        self.assertTrue(relay.restricted(dict(access="INTERNAL_UNKNOWN"), comment=True))

    def test_missing_membership_never_pings(self):
        self.cfg = replace(self.cfg, personal_details=False)
        self.enqueue()
        rows = [{"member": {"id": USER, "is_active": True, "display_name":"former"}}]
        with patch.object(relay, "project_read", side_effect=lambda c,p: rows if p=="project-members-lite/" else self.read(c,p)):
            self.drain()
        self.assertEqual(self.states()[DESTS[PERSONAL]], "HELD")
        self.assertEqual([k for k,_ in self.sent], [ARCHIVE])
        with self.assertRaises(ValueError):
            configure.members(rows)

    def test_initial_429_recovers_once_after_restart(self):
        self.cfg = replace(self.cfg, personal_details=False)
        error = HTTPError("https://example.invalid",429,"",{"Retry-After":"12"},None)
        def read(cfg,path):
            if "comments/" in path:
                raise error
            return self.read(cfg,path)
        with patch.object(relay.time,"time",return_value=100), patch.object(relay,"project_read",read):
            ev = self.enqueue()
        with self.q.db() as db:
            self.assertEqual(db.execute("SELECT routed FROM events").fetchone(),(0,))
        self.drain()
        self.assertEqual(self.states(),{DESTS[ARCHIVE]:"SENT"})
        self.q = relay.Queue(self.q.path)
        self.assertFalse(self.q.enqueue(ev))
        with patch.object(relay.time,"time",return_value=111):
            self.assertFalse(self.q.route_one(self.cfg,DESTS))
        with patch.object(relay.time,"time",return_value=112):
            self.assertTrue(self.q.route_one(self.cfg,DESTS))
        self.drain()
        self.assertFalse(self.q.route_one(self.cfg,DESTS))
        self.assertEqual([h for h,_ in self.sent],[ARCHIVE,PERSONAL])

    def check_edited_retry(self, archive_state, *, known_mention=False, owner=False):
        self.item["assignees"] = [USER] if owner else []
        self.data["comment_html"] = mention(USER) if known_mention else ""
        error = HTTPError("https://example.invalid", 429, "", {"Retry-After":"5"}, None)
        self.addCleanup(error.close)

        def limited(cfg, path):
            if "comments/" in path:
                raise error
            return self.read(cfg, path)

        with patch.object(relay.time, "time", return_value=100), patch.object(relay, "project_read", limited):
            ev = self.enqueue()
        self.assertNotIn("assignee-lookup", self.states())
        receipt = "prior" if archive_state == "SENT" else ""

        def post(hook, msg):
            self.assertEqual(hook, ARCHIVE)
            return archive_state, receipt, 0

        self.assertTrue(self.q.send_one(self.cfg, DESTS, post))
        self.data.update(edited_at="2026-01-01T16:00:04Z",
                         comment_html=self.data["comment_html"] + mention(OTHER))
        for i in range(2):
            self.q = relay.Queue(self.q.path)
            self.assertFalse(self.q.enqueue(ev))
            with patch.object(relay.time, "time", return_value=105+i):
                self.assertEqual(self.q.route_one(self.cfg, DESTS), i == 0)
            self.drain()
        self.assertEqual([h for h,_ in self.sent], [PERSONAL] if owner or known_mention else [])
        with self.q.db() as db:
            self.assertEqual(db.execute("SELECT state,receipt,attempts FROM deliveries WHERE channel=?",
                                        (DESTS[ARCHIVE],)).fetchall(), [(archive_state,receipt,1)])
            audit = db.execute("SELECT state,users,attempts FROM deliveries WHERE channel='assignee-lookup'")
            self.assertEqual(audit.fetchall(), [("HELD", "[]", 0)])
            self.assertFalse(db.execute("SELECT 1 FROM route_retry").fetchall())
            payload = json.loads(db.execute("SELECT payload FROM events").fetchone()[0])
            self.assertNotIn(OTHER, payload["mentions"])

    def test_edited_retry_no_webhook_mention_keeps_sent(self):
        self.check_edited_retry("SENT")

    def test_edited_retry_keeps_assignee_and_unknown(self):
        self.check_edited_retry("UNKNOWN", owner=True)

    def test_edited_retry_keeps_verified_webhook_mention(self):
        self.check_edited_retry("SENT", known_mention=True)

    def test_first_read_already_edited_does_not_create_retry_audit(self):
        self.data.update(edited_at="2026-01-01T16:00:04Z",comment_html=mention(OTHER))
        raw = event("issue_comment", **dict(self.data,comment_html=""))
        self.q.enqueue(relay.normalize(raw,self.cfg))
        self.q.route_one(self.cfg,DESTS)
        self.drain()
        self.assertEqual(self.states(),{DESTS[ARCHIVE]:"SENT",DESTS[PERSONAL]:"SENT"})

    def test_personal_ticket_legacy_limit_is_200(self):
        text="가"*199+"🌿"+"나"*900
        for long in (False,True):
            for cap in (0,1000):
                with self.subTest(long=long,cap=cap):
                    cfg=replace(self.cfg,long_comments=long,ticket_body_limit=cap)
                    card=relay.detail_embed(cfg,relay.normalize(event(),cfg),["1"*18],
                                            {"body":text},{})["embeds"][0]
                    self.assertEqual(cards.units(policy.preview(card)),cap or 200)
                    self.assertIn("본문 전체 확인",card["fields"][-1]["value"])

    def verify_missing(self, failure, *, ticket=False, anonymous=False, error=None):
        raw = event() if ticket else event("issue_comment", **self.data)
        if anonymous:
            for key in ("actor","created_by","creator"):
                raw["data"].pop(key,None)
        def broken(c, path):
            if failure in path:
                raise error or TimeoutError()
            return self.read(c,path)
        ev = relay.normalize(raw,self.cfg)
        self.q.enqueue(ev)
        with patch.object(relay,"project_read",side_effect=broken):
            for i,t in enumerate([100,105,115,135,225]):
                with patch.object(relay.time,"time",return_value=t):
                    self.assertTrue(self.q.route_one(self.cfg,DESTS))
                    self.assertFalse(self.q.route_one(self.cfg,DESTS))
                if i<4:
                    self.assertNotIn("assignee-lookup",self.states())
                    self.q = relay.Queue(self.q.path)
        self.q = relay.Queue(self.q.path)
        self.assertFalse(self.q.enqueue(ev))
        self.assertFalse(self.q.route_one(self.cfg,DESTS))
        self.drain()
        self.assertEqual(self.states(), {DESTS[ARCHIVE]:"SENT", "assignee-lookup":"HELD"})
        self.assertEqual(len(self.sent),1)

    def test_comment_lookup_timeout(self):
        self.verify_missing("comments/")

    def test_comment_lookup_429_exhaustion(self):
        self.verify_missing("comments/",error=HTTPError("https://example.invalid",429,"",{},None))

    def test_initial_503_directory_recovers_after_restart(self):
        self.data["comment_html"]="<p>@둘</p>"
        self.cfg=replace(self.cfg,aliases={"둘":OTHER})
        with patch.object(relay.time,"time",return_value=100), patch.object(
                relay,"mention_directory",side_effect=HTTPError("https://example.invalid",503,"",{},None)):
            self.enqueue()
        self.q=relay.Queue(self.q.path)
        with patch.object(relay.time,"time",return_value=105):
            self.assertTrue(self.q.route_one(self.cfg,DESTS))
        self.drain()
        self.assertEqual(len(self.sent),3)
        self.assertEqual(len(set(h for h,_ in self.sent)),3)

    def test_rate_limit_bound_and_fractional_delay(self):
        with patch.object(relay.time,"time",return_value=100):
            self.assertIsNone(relay.read_retry_at(relay.ReadDeferred("3601"),0))
            self.assertEqual(relay.read_retry_at(relay.ReadDeferred("2.1"),0),103)
            self.assertEqual(relay.read_retry_at(relay.ReadDeferred("Thu, 01 Jan 1970 00:02:00 GMT"),0),120)

    def test_missing_author_and_comment(self):
        self.verify_missing("comments/",anonymous=True)

    def test_directory_failure(self):
        self.data["comment_html"] = "<p>@둘</p>"
        self.verify_missing("project-members-lite/")

    def test_full_ticket_failure(self):
        self.verify_missing("work-items/",ticket=True)

    def test_unrelated_event_routes_while_first_is_waiting(self):
        self.cfg = replace(self.cfg, personal_details=False)
        with patch.object(relay.time,"time",return_value=100), patch.object(
                relay,"project_read",side_effect=TimeoutError):
            self.enqueue()
        with patch.object(relay.time,"time",return_value=101):
            self.enqueue(ticket=True)
            self.drain()
        self.assertCountEqual([k for k,_ in self.sent],[ARCHIVE,ARCHIVE,PERSONAL])
        with patch.object(relay.time,"time",return_value=105):
            self.assertTrue(self.q.route_one(self.cfg,DESTS))
        self.drain()
        self.assertEqual([k for k,_ in self.sent].count(PERSONAL),2)
        with self.q.db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM route_retry").fetchone(),(0,))

    def test_retry_never_expands_to_replacement_owner(self):
        def fail(cfg,path):
            if "comments/" in path:
                raise TimeoutError
            return self.read(cfg,path)
        with patch.object(relay.time,"time",return_value=100), patch.object(relay,"project_read",fail):
            self.enqueue()
        self.item["assignees"]=[OTHER]
        self.q.route_one(self.cfg,DESTS)
        self.drain()
        self.assertEqual(self.states(),{DESTS[ARCHIVE]:"SENT","assignee-lookup":"HELD"})

    def test_initial_item_timeout_retains_webhook_assignee_boundary(self):
        with patch.object(relay.time,"time",return_value=100),patch.object(
                relay,"project_read",side_effect=TimeoutError):
            self.enqueue(ticket=True)
        self.item["assignees"]=[OTHER]
        self.q.route_one(self.cfg,DESTS)
        self.drain()
        self.assertEqual([h for h,_ in self.sent],[ARCHIVE])
        self.assertEqual(self.states()["assignee-lookup"],"HELD")

    def test_retry_does_not_replace_unknown_or_redirect(self):
        with patch.object(relay.time,"time",return_value=100), patch.object(
                relay,"project_read",side_effect=TimeoutError):
            self.enqueue()
        self.q.send_one(self.cfg,DESTS,lambda *_:("UNKNOWN","",0))
        self.q = relay.Queue(self.q.path)
        self.q.route_one(replace(self.cfg,routes={}),DESTS)
        self.drain()
        self.assertEqual(self.states(),{DESTS[ARCHIVE]:"UNKNOWN","assignee-lookup":"HELD"})
        self.assertFalse(self.sent)

    def test_expired_credentials_never_post(self):
        with patch.object(relay,"project_read",relay_original_read), self.assertLogs(relay.LOG) as log:
            def unauthorized(url,**kwargs):
                if url==ARCHIVE:
                    return metadata(url,**kwargs)
                raise HTTPError(url,401,"",{},None)
            with patch.object(relay,"exchange",side_effect=unauthorized):
                self.enqueue()
                self.drain()
        self.assertIn("Plane GET 401",str(log.output))
        self.assertEqual(self.states(),{DESTS[ARCHIVE]:"HELD","assignee-lookup":"HELD"})
        self.assertFalse(self.sent)

    def test_public_recovers_after_75_seconds(self):
        self.enqueue()
        for t in (100,105,115,135):
            with patch.object(relay.time,"time",return_value=t),patch.object(
                    relay,"project_read",side_effect=TimeoutError):
                self.drain()
        self.assertEqual(set(self.states().values()),{"RETRY"})
        self.active.remove(USER)
        with patch.object(relay.time,"time",return_value=225):
            self.drain()
        self.assertEqual(self.states(),{DESTS[ARCHIVE]:"SENT",DESTS[PERSONAL]:"HELD"})

    def test_external_without_policy_holds_even_summary(self):
        self.cfg=replace(self.cfg,archive_details=False,personal_details=False)
        self.data.update(access="EXTERNAL")
        self.enqueue()
        self.drain()
        self.assertFalse(self.sent)
        self.assertEqual(set(self.states().values()),{"HELD"})

    def test_empty_fallback_can_recover_later(self):
        with self.q.db(fallback=True):
            pass
        self.q.recover_one()
        with self.q.db(fallback=True) as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(),("ok",))
        self.assertFalse(self.q.route_one(self.cfg,DESTS))

    def test_unknown_word_is_not_a_registered_mention(self):
        self.data["comment_html"]="<p>@param</p>"
        self.enqueue()
        self.drain()
        self.assertEqual(self.states(),{DESTS[ARCHIVE]:"SENT",DESTS[PERSONAL]:"SENT"})

    def test_read_backoff_then_revocation(self):
        self.enqueue()
        self.q.send_one(self.cfg,DESTS,lambda *_:("SENT","1",0))
        error = HTTPError("https://example.invalid",429,"",{"Retry-After":"9"},None)
        with patch.object(relay.time,"time",return_value=100), patch.object(relay,"project_read",side_effect=error):
            self.drain()
        with self.q.db() as db:
            self.assertEqual(db.execute("SELECT state,next_try FROM deliveries WHERE channel=?",
                                        (DESTS[PERSONAL],)).fetchone(), ("RETRY",109))
        self.active.remove(USER)
        self.drain()
        self.assertEqual(self.sent,[])
        self.assertEqual(self.states()[DESTS[PERSONAL]],"HELD")

    def test_transient_exhaustion_is_not_unconfirmed_post(self):
        self.enqueue()
        with patch.object(relay,"discord_channel",side_effect=TimeoutError):
            for t in range(100,601,100):
                with patch.object(relay.time,"time",return_value=t):
                    self.drain()
        self.assertEqual(set(self.states().values()),{"HELD"})
        self.assertFalse(self.sent)

    def test_transient_503_then_success(self):
        self.enqueue()
        with patch.object(relay.time,"time",return_value=100), patch.object(
                relay,"discord_channel",side_effect=HTTPError("https://example.invalid",503,"",{},None)):
            self.drain()
        self.assertEqual(set(self.states().values()),{"RETRY"})
        self.drain()
        self.assertEqual(len(self.sent),2)
        self.assertEqual(set(self.states().values()),{"SENT"})

    def test_durable_fallback_is_normalized_and_idempotent(self):
        raw = event("issue_comment", **self.data)
        ev = relay.normalize(raw,self.cfg)
        with patch.object(self.q,"enqueue",side_effect=sqlite3.OperationalError("temporary")), self.assertLogs(relay.LOG):
            self.q.accept(ev)
            self.q.accept(ev)
        with self.q.db(fallback=True) as db:
            rows = db.execute("SELECT normalized FROM pending").fetchall()
            self.assertEqual(len(rows),1)
            self.assertNotIn("검토",rows[0][0])
        self.q.enqueue(ev)  # Simulate main commit with interrupted cleanup.
        self.q = relay.Queue(self.q.path)
        self.q.recover_one()
        with self.q.db(fallback=True) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM pending").fetchone(),(0,))
        with self.q.db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM events").fetchone(),(1,))

    def test_no_false_ack_if_both_stores_fail(self):
        with patch.object(self.q,"db",side_effect=sqlite3.OperationalError("sensitive")), self.assertLogs(relay.LOG) as log:
            with self.assertRaises(sqlite3.Error):
                self.q.accept({})
        self.assertNotIn("sensitive",str(log.output))
        self.assertIn("CRITICAL",str(log.output))


class Boundaries(unittest.TestCase):
    def test_connection_deadline_and_limit(self):
        class One(relay.Ingress):
            max_clients = 1
            deadline = 0.5
        entered = threading.Event()
        class Slow(relay.handler(CFG,None)):
            def handle(self):
                entered.set()
                super().handle()
        with One(("127.0.0.1",0), Slow) as server:
            t = threading.Thread(target=server.serve_forever,daemon=True)
            t.start()
            try:
                with socket.create_connection(server.server_address,timeout=3) as first:
                    self.assertTrue(entered.wait(2))
                    with socket.create_connection(server.server_address,timeout=3) as extra:
                        self.assertIn(b"503 Service Unavailable",extra.recv(256))
                    self.assertEqual(first.recv(1),b"")
            finally:
                server.shutdown()
                t.join(2)

    def test_units_do_not_start_stopped_relay(self):
        path=Path(__file__).parent
        for suffix in ("","-tunnel"):
            data=(path/("plane-notify"+suffix+".service")).read_text()
            self.assertIn("PrivateDevices=yes",data)
            self.assertIn("SystemCallFilter=@system-service",data)
            self.assertIn("RestrictAddressFamilies=",data)
            if suffix:
                self.assertNotRegex(data,r"(?m)^(?:Wants|Requires)=.*plane-notify\.service")
                self.assertIn("After=network-online.target plane-notify.service",data)

    def test_unassignment_only_minimum_when_still_readable(self):
        sel=replace(shared.SEL,label="담당자 해제",previous=(shared.A,))
        current=replace(shared.CUR,owners=(shared.B,))
        result=shared.build(sel,current)
        self.assertEqual(result.state,"SUMMARY")
        self.assertNotIn(current.title,str(result.payload))
        self.assertEqual(shared.build(sel,replace(current,personal_read=False)).state,"HELD")
        self.assertEqual(shared.build(replace(sel,previous=()),current).state,"HELD")

    def test_mask_and_prose(self):
        for label in ("비번","PW","pwd","시크릿","서비스 키","credential","OTP"):
            for sep in (": ","=","\n"):
                self.assertNotIn("SAMPLE",cards.comment_text(label+sep+"SAMPLE"))
        for line in ("task-204 일정 확인","암호화 처리 일정 검토","tokenizer 테스트"):
            self.assertEqual(cards.comment_text(line),line)

    def test_palette_not_event_subscription(self):
        for name,color in [("검토 요청",0xF1C40F),("수정 요청",0xE74C3C),("업무 완료",0x2ECC71),
                           ("담당자 변경",0xE67E22),("발송 장애",0x992D22)]:
            self.assertEqual(cards.EVENT_COLORS[name],color)
            self.assertIsNone(relay.normalize(event(name),CFG))

    def test_extended_credential_labels_and_full_sentence(self):
        for label in ("패스코드","엑세스 키","암 호","passphrase","인증번호","접속키","pass"):
            self.assertNotIn("SAMPLE",cards.comment_text(label+": SAMPLE"))
        for line in ("토큰 사용량 집계를 고쳤습니다","webhook 재시도 문서 확인 부탁","토큰 사용량 통계 검토"):
            self.assertEqual(cards.comment_text(line),line)
            self.assertNotIn("SAMPLE",cards.comment_text(line+" = SAMPLE"))
        self.assertNotIn("SAMPLE",cards.comment_text("host="*16000+"SAMPLE"))
