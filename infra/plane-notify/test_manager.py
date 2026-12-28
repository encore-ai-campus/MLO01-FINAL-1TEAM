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

    def verify_missing(self, failure, *, ticket=False, anonymous=False):
        raw = event() if ticket else event("issue_comment", **self.data)
        if anonymous:
            for key in ("actor","created_by","creator"):
                raw["data"].pop(key,None)
        def broken(c, path):
            if failure in path:
                raise TimeoutError
            return self.read(c,path)
        ev = relay.normalize(raw,self.cfg)
        self.q.enqueue(ev)
        with patch.object(relay,"project_read",side_effect=broken):
            self.q.route_one(self.cfg,DESTS)
        self.q = relay.Queue(self.q.path)
        self.assertFalse(self.q.enqueue(ev))
        self.assertFalse(self.q.route_one(self.cfg,DESTS))
        self.drain()
        self.assertEqual(self.states(), {DESTS[ARCHIVE]:"SENT", "assignee-lookup":"HELD"})
        self.assertEqual(len(self.sent),1)

    def test_comment_lookup_timeout(self):
        self.verify_missing("comments/")

    def test_missing_author_and_comment(self):
        self.verify_missing("comments/",anonymous=True)

    def test_directory_failure(self):
        self.data["comment_html"] = "<p>@둘</p>"
        self.verify_missing("project-members-lite/")

    def test_full_ticket_failure(self):
        self.verify_missing("work-items/",ticket=True)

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
                        self.assertEqual(extra.recv(1),b"")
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
