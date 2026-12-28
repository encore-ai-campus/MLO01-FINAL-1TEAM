import hashlib
import hmac
import json
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from dataclasses import replace
from urllib.error import HTTPError, URLError
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch
from http.server import HTTPServer

import relay

WS = "00000000-0000-4000-8000-000000000001"
PROJECT = "00000000-0000-4000-8000-000000000002"
ISSUE = "00000000-0000-4000-8000-000000000003"
COMMENT = "00000000-0000-4000-8000-000000000004"
USER = "00000000-0000-4000-8000-000000000005"
OTHER = "00000000-0000-4000-8000-000000000006"
PAGE = "00000000-0000-4000-8000-000000000007"
ARCHIVE = "https://discord.com/api/webhooks/1000/synthetic"
PERSONAL = "https://discord.com/api/webhooks/2000/synthetic"
U = "123456789012345678"
DEST = {ARCHIVE: "100000000000000001", PERSONAL: "100000000000000002"}
CONFIG = relay.Config(WS, PROJECT, "example", "https://example.invalid", "synthetic-secret",
                      ARCHIVE, {USER: (PERSONAL, U)}, ticket_mode="full")


def event(event="issue", action="created", **extra):
    return {"workspace_id": WS, "event": event, "action": action,
            "data": {"id": ISSUE, "project": PROJECT, "creator": OTHER, "created_by": OTHER,
                     "assignees": [USER, USER], "sequence_id": 42,
                     "created_at": "2026-01-01T16:00:00Z", **extra}}


class RelayTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.q = relay.Queue(str(Path(self.tmp.name) / "state.sqlite3"))
        # Provide only the synthetic archive metadata unless a test supplies its own API.
        def archive_only(url, **kwargs):
            self.assertEqual(url, ARCHIVE)
            return {"type": 1, "id": "1000", "channel_id": DEST[ARCHIVE]}
        api = patch.object(relay, "exchange", side_effect=archive_only)
        api.start()
        self.addCleanup(api.stop)

    def test_legacy_and_v2_create(self):
        old = relay.normalize(event(), CONFIG)
        new = relay.normalize(event("workitem.created"), CONFIG)
        self.assertEqual(old, new)
        self.assertEqual(old["time"][0], "2026-01-02 01:00:00 KST")
        self.assertEqual(old["assignees"], [USER])
        self.assertEqual(relay.normalize(event(action="create"), CONFIG), old)

    def test_ignore_updates_deletes_and_scope(self):
        for raw in (event(action="updated"), event(action="deleted"), event("project"),
                    event(project=OTHER), {**event(), "workspace_id": OTHER},
                    event("issue_comment", id=COMMENT)):
            self.assertIsNone(relay.normalize(raw, CONFIG))

    def test_comment_and_privacy(self):
        raw = event("issue_comment", id=COMMENT, issue=ISSUE,
                    comment_stripped="@everyone TOP SECRET", name="TOP SECRET")
        msg = relay.normalize(raw, CONFIG)
        self.assertEqual(msg["item"], ISSUE)
        self.assertEqual(msg["kind"], "comment")
        rendered = json.dumps(relay.embed(CONFIG, msg, [U]), ensure_ascii=False)
        self.assertNotIn("TOP SECRET", rendered)
        self.assertNotIn("@everyone", rendered)
        self.assertEqual(relay.embed(CONFIG, msg, [U])["allowed_mentions"]["users"], [U])

    def test_signature(self):
        raw = json.dumps(event()).encode()
        sig = hmac.new(CONFIG.secret.encode(), raw, hashlib.sha256).hexdigest()
        self.assertTrue(relay.signed(raw, sig, CONFIG.secret))
        self.assertFalse(relay.signed(raw + b" ", sig, CONFIG.secret))
        self.assertFalse(relay.signed(raw, "", CONFIG.secret))

    def test_default_ticket_owner_and_archive_opt_in(self):
        cfg = replace(CONFIG, ticket_mode="off")
        for name in ("issue", "workitem.created"):
            self.assertIsNone(relay.normalize(event(name), cfg))
        for name in ("issue_comment", "workitem.comment.created"):
            self.assertEqual(relay.normalize(event(name, issue=ISSUE, id=COMMENT), cfg)["kind"], "comment")
        archive = replace(cfg, ticket_mode="archive")
        self.q.enqueue(relay.normalize(event(), archive))
        self.q.route_one(archive, DEST)
        with self.q.db() as db:
            self.assertEqual(db.execute("SELECT channel,users FROM deliveries").fetchall(), [(DEST[ARCHIVE], "[]")])

    def test_ticket_mode_downgrade_before_route_or_send(self):
        for mode in ("off", "archive"):
            for routed in (False, True):
                q = relay.Queue(str(Path(self.tmp.name) / f"{mode}-{routed}.db"))
                cfg = replace(CONFIG, ticket_mode=mode)
                q.enqueue(relay.normalize(event(), CONFIG))
                q.route_one(CONFIG if routed else cfg, DEST)
                sent = []

                def post(url, msg):
                    sent.append((url, msg["content"]))
                    return "SENT", U, 0

                while q.send_one(cfg, DEST, post):
                    pass
                self.assertEqual(sent, [] if mode == "off" else [(ARCHIVE, "")])

    def test_personal_revalidation(self):
        for raw in (event(), event("issue_comment", issue=ISSUE, id=COMMENT)):
            for retry in (False, True):
                for change in ("unchanged", "discord_id", "removed", "reassigned", "key", "unavailable",
                               "channel", "scope", "legacy", "unassigned", "same_id_other_member"):
                    with self.subTest(kind=raw["event"], retry=retry, change=change):
                        self.check_delivery(raw, retry, change)

    def check_delivery(self, raw, retry, change):
        name = f"{raw['event']}-{retry}-{change}.db"
        q = relay.Queue(str(Path(self.tmp.name) / name))
        cfg = replace(CONFIG, api_key="synthetic")
        dest = DEST.copy()
        q.enqueue(relay.normalize(raw, cfg))
        sent = []
        current = {"id": ISSUE, "assignees": [USER], "project": PROJECT, "created_by": OTHER}
        metadata = {"type": 1, "id": "2000", "channel_id": DEST[PERSONAL]}

        def read(url, **kwargs):
            if url == ARCHIVE:
                return {"type": 1, "id": "1000", "channel_id": DEST[ARCHIVE]}
            if "/comments/" in url:
                return dict(id=COMMENT, issue=ISSUE, project=PROJECT, workspace=WS, actor=OTHER)
            if url.endswith("/project-members-lite/"):
                return [{"id": USER, "is_active": True}]
            if url == PERSONAL:
                return metadata
            if not current:
                raise URLError("unavailable")
            return current

        def post(url, msg):
            sent.append((url, msg["allowed_mentions"]["users"]))
            return "SENT", U, 0

        with patch.object(relay, "exchange", side_effect=read):
            q.route_one(cfg, dest)
            self.assertTrue(q.send_one(cfg, dest, post))
            if retry:
                with patch.object(relay, "time") as clock:
                    clock.time.return_value = 100
                    self.assertTrue(q.send_one(cfg, dest, lambda *_: ("RETRY", "", 102)))
                with q.db() as db:
                    self.assertEqual(db.execute("SELECT state FROM deliveries WHERE channel=?",
                                                (dest[PERSONAL],)).fetchone(), ("RETRY",))
            if change == "discord_id":
                cfg = replace(cfg, routes={USER: (PERSONAL, "223456789012345678")})
            elif change == "removed":
                cfg = replace(cfg, routes={})
                dest.pop(PERSONAL)
            elif change == "reassigned":
                current["assignees"] = [OTHER]
            elif change == "same_id_other_member":
                current["assignees"] = [WS]
                cfg = replace(cfg, routes={WS: (PERSONAL, U)})
            elif change == "key":
                cfg = replace(cfg, api_key="")
            elif change == "unavailable":
                current.clear()
            elif change == "channel":
                metadata["channel_id"] = DEST[ARCHIVE]
            elif change == "scope":
                current["project"] = OTHER
            elif change == "legacy":
                with q.db() as db:
                    db.execute("UPDATE events SET payload=?", (json.dumps(relay.normalize(raw, cfg)),))
            elif change == "unassigned":
                current["assignees"] = []
            reopened = relay.Queue(q.path)
            self.assertTrue(reopened.send_one(cfg, dest, post))
            self.assertFalse(reopened.send_one(cfg, dest, post))
        expected = [(ARCHIVE, [])]
        if change == "unchanged":
            expected.append((PERSONAL, [U]))
        self.assertEqual(sent, expected)
        with reopened.db() as db:
            self.assertEqual(db.execute("SELECT state FROM deliveries WHERE channel=?", (DEST[PERSONAL],)).fetchone(),
                             ("SENT" if change == "unchanged" else "RETRY" if change == "unavailable" else "HELD",))

    def test_comment_429_recheck_without_restart(self):
        cfg = replace(CONFIG, api_key="synthetic", ticket_mode="off")
        comment = event("issue_comment", id=COMMENT, issue=ISSUE, assignees=[])
        self.q.enqueue(relay.normalize(comment, cfg))
        posts = []
        owner = USER

        def exchange(url, message=None, **kwargs):
            if message is None:
                if url == ARCHIVE:
                    return {"type": 1, "id": "1000", "channel_id": DEST[ARCHIVE]}
                if "/comments/" in url:
                    return dict(id=COMMENT, issue=ISSUE, project=PROJECT, workspace=WS, actor=OTHER)
                if url.endswith("/project-members-lite/"):
                    return [{"id": USER, "is_active": True}]
                if url == PERSONAL:
                    return {"type": 1, "id": "2000", "channel_id": DEST[PERSONAL]}
                return {"id": ISSUE, "project": PROJECT, "assignees": [owner]}
            posts.append(url)
            if url == relay.discord_url(PERSONAL, True):
                raise HTTPError(url, 429, "", {"Retry-After": "5"}, None)
            return {"id": U, "mentions": []}

        with patch.object(relay, "exchange", side_effect=exchange), patch.object(relay, "time") as clock:
            clock.time.return_value = 100
            self.q.route_one(cfg, DEST)
            self.assertTrue(self.q.send_one(cfg, DEST))
            self.assertTrue(self.q.send_one(cfg, DEST))
            self.assertFalse(self.q.send_one(cfg, DEST))
            owner = OTHER
            clock.time.return_value = 105
            self.assertTrue(self.q.send_one(cfg, DEST))
            self.assertFalse(self.q.send_one(cfg, DEST))
        self.assertEqual(posts, [relay.discord_url(ARCHIVE, True), relay.discord_url(PERSONAL, True)])
        with self.q.db() as db:
            self.assertEqual(db.execute("SELECT state,attempts FROM deliveries ORDER BY rowid").fetchall(),
                             [("SENT", 1), ("HELD", 2)])

    def test_first_page_scan_overlap(self):
        cfg = replace(CONFIG, page_poll=True, page_webhook=True)
        start = datetime(2026, 1, 1, tzinfo=timezone.utc)
        for order in ("poll-first", "webhook-first", "poll-only"):
            with self.subTest(order=order):
                q = relay.Queue(str(Path(self.tmp.name) / f"{order}.db"))
                q.start_page_scan(start)
                q = relay.Queue(q.path)
                pages = [event("page.created", id=ident, access=access,
                               created_at=(start + timedelta(seconds=delta)).isoformat())
                         for ident, access, delta in ((ISSUE, 0, -1), (COMMENT, 0, 0), (PAGE, 0, 1),
                                                      (USER, 1, 1), (OTHER, None, 1))]
                pages.append(event("page.created", id=WS, access=0, created_at=None))

                def receive():
                    for raw in pages:
                        item = relay.normalize(raw, cfg)
                        if item:
                            q.enqueue(item)

                if order == "webhook-first":
                    receive()
                q.pages([raw["data"] for raw in pages], cfg, start + timedelta(seconds=10))
                if order == "poll-first":
                    receive()
                self.assertTrue(q.route_one(cfg, DEST))
                self.assertFalse(q.route_one(cfg, DEST))
                with q.db() as db:
                    self.assertEqual(db.execute("SELECT event,channel,users FROM deliveries").fetchall(),
                                     [("page:" + PAGE, DEST[ARCHIVE], "[]")])

    def test_duplicate_and_route(self):
        item = relay.normalize(event(), CONFIG)
        self.assertTrue(self.q.enqueue(item))
        self.assertFalse(self.q.enqueue(item))
        with patch.object(relay, "project_read", return_value=event()["data"]):
            self.assertTrue(self.q.route_one(replace(CONFIG, api_key="fixture"), DEST))
        self.assertFalse(self.q.route_one(CONFIG, DEST))
        sent = []
        def post(url, payload):
            sent.append((url, payload))
            return "SENT", U, 0
        self.assertTrue(self.q.send_one(CONFIG, DEST, post))
        with patch.object(relay, "exchange", side_effect=[
            {"type": 1, "id": "2000", "channel_id": DEST[PERSONAL]},
            {"id": ISSUE, "assignees": [USER], "created_by": OTHER}, [{"id": USER, "is_active": True}]
        ]):
            self.assertTrue(self.q.send_one(replace(CONFIG, api_key="synthetic"), DEST, post))
        self.assertFalse(self.q.send_one(CONFIG, DEST, post))
        self.assertEqual({url for url, _ in sent}, {ARCHIVE, PERSONAL})
        self.assertEqual(sent[0][1]["allowed_mentions"]["users"], [])
        self.assertEqual(sent[1][1]["allowed_mentions"]["users"], [U])

    def test_self_no_ping(self):
        item = relay.normalize(event(created_by=USER), CONFIG)
        self.q.enqueue(item)
        with patch.object(relay, "project_read", return_value=event(created_by=USER)["data"]):
            self.q.route_one(replace(CONFIG, api_key="fixture"), DEST)
        with self.q.db() as db:
            self.assertEqual(db.execute("SELECT channel FROM deliveries").fetchall(), [(DEST[ARCHIVE],)])

    def test_unknown_not_replayed(self):
        self.q.enqueue(relay.normalize(event(), CONFIG))
        self.q.route_one(CONFIG, DEST)
        while self.q.send_one(CONFIG, DEST, lambda *_: ("UNKNOWN", "", 0)):
            pass
        reopened = relay.Queue(self.q.path)
        self.assertFalse(reopened.send_one(CONFIG, DEST, lambda *_: self.fail("unexpected replay")))

    def test_crash_sending_never_replayed(self):
        self.q.enqueue(relay.normalize(event(), CONFIG))
        self.q.route_one(CONFIG, DEST)
        with self.q.db() as db:
            db.execute("UPDATE deliveries SET state='SENDING'")
        reopened = relay.Queue(self.q.path)
        with reopened.db() as db:
            self.assertEqual(db.execute("SELECT DISTINCT state FROM deliveries").fetchall(), [("UNKNOWN",)])

    def test_explicit_retry_delayed(self):
        self.q.enqueue(relay.normalize(event(), CONFIG))
        self.q.route_one(CONFIG, DEST)
        while self.q.send_one(CONFIG, DEST, lambda *_: ("RETRY", "", relay.time.time() + 60)):
            pass
        self.assertFalse(self.q.send_one(CONFIG, DEST, lambda *_: self.fail("early retry")))

    def test_page_private_and_missing_access(self):
        cfg = replace(CONFIG, page_poll=True, page_webhook=True)
        self.q.pages([], cfg)
        for access in (1, None, False, "0", "missing"):
            fields = {} if access == "missing" else {"access": access}
            raw = event("page.created", id=PAGE, **fields)
            for source in ("webhook", "poll"):
                self.assertIsNone(relay.normalize(raw, cfg, source=source))
        self.assertIsNotNone(relay.normalize(event("page.created", id=PAGE, access=0), cfg))

    def test_page_switches_from_environment(self):
        env = {"PLANE_WORKSPACE_ID": WS, "PLANE_PROJECT_ID": PROJECT,
               "PLANE_WORKSPACE_SLUG": "example", "PLANE_BASE_URL": CONFIG.base_url,
               "PLANE_WEBHOOK_SECRET": CONFIG.secret, "PLANE_DISCORD_ARCHIVE": ARCHIVE,
               "PLANE_AUDIENCE_VERIFIED": "yes", "PLANE_API_KEY": "synthetic-read-only"}
        for wh, poll in ((None, None), ("1", "0"), ("0", "1"), ("1", "1"), ("yes", "true")):
            overrides = {} if wh is None else {"PLANE_PAGE_POLL": poll, "PLANE_PAGE_WEBHOOK": wh}
            with patch.dict(relay.os.environ, {**env, **overrides}, clear=True):
                cfg = relay.Config.from_env()
                self.assertEqual(cfg.ticket_mode, "off")
                self.assertEqual((cfg.page_webhook, cfg.page_poll), (wh == "1", poll == "1"))

        with patch.dict(relay.os.environ, {**env, "PLANE_TICKET_MODE": "invalid"}, clear=True):
            with self.assertRaises(ValueError):
                relay.Config.from_env()

    def test_page_sources_http_and_poll(self):
        for wh, poll in ((False, False), (True, False), (False, True), (True, True)):
            for poll_first in (False, True):
                with self.subTest(webhook=wh, poll=poll, poll_first=poll_first):
                    cfg = replace(CONFIG, page_webhook=wh, page_poll=poll)
                    q = relay.Queue(str(Path(self.tmp.name) / f"{wh}-{poll}-{poll_first}.db"))
                    q.pages([], cfg)
                    future = (datetime.now(timezone.utc) + timedelta(seconds=2)).isoformat()
                    raw = event("page.created", id=PAGE, access=0, created_at=future,
                                assignees=[USER], assignee_ids=[USER], source="poll")
                    if poll_first:
                        q.pages([raw["data"]], cfg)
                    body = json.dumps(raw).encode()
                    sig = hmac.new(cfg.secret.encode(), body, hashlib.sha256).hexdigest()
                    with HTTPServer(("127.0.0.1", 0), relay.handler(cfg, q)) as server:
                        thread = threading.Thread(target=server.handle_request, daemon=True)
                        thread.start()
                        c = HTTPConnection("127.0.0.1", server.server_port, timeout=2)
                        c.request("POST", "/webhooks/plane", body, {"X-Plane-Signature": sig})
                        self.assertEqual(c.getresponse().status, 202)
                        c.close()
                        thread.join(2)
                    with q.db() as db:
                        self.assertEqual(db.execute("SELECT COUNT(*) FROM events").fetchone()[0],
                                         int(wh or (poll_first and poll)))
                        self.assertEqual(db.execute("SELECT COUNT(*) FROM flags").fetchone()[0], int(poll))
                    if not poll_first:
                        q.pages([raw["data"]], cfg)
                    self.assertEqual(q.route_one(cfg, DEST), wh or poll)
                    self.assertFalse(q.route_one(cfg, DEST))
                    with q.db() as db:
                        deliveries = db.execute("SELECT channel,users FROM deliveries").fetchall()
                        self.assertEqual(deliveries, [(DEST[ARCHIVE], "[]")] if wh or poll else [])
                        for row in db.execute("SELECT payload FROM events"):
                            self.assertEqual(json.loads(row[0])["assignees"], [])

    def test_page_old_queue_cannot_mention_or_use_personal_channel(self):
        cfg = replace(CONFIG, page_webhook=True)
        item = relay.normalize(event("page.created", id=PAGE, access=0), cfg)
        item["assignees"] = [USER]
        self.q.enqueue(item)
        self.q.route_one(cfg, DEST)
        with self.q.db() as db:
            self.assertEqual(db.execute("SELECT channel FROM deliveries").fetchall(), [(DEST[ARCHIVE],)])
            db.execute("INSERT INTO deliveries(event,channel,users) VALUES (?,?,?)",
                       ("page:" + PAGE, DEST[PERSONAL], json.dumps([U])))
            db.execute("UPDATE deliveries SET users=?", (json.dumps([U]),))
        sent = []
        def post(url, msg):
            sent.append((url, msg["content"], msg["allowed_mentions"]["users"]))
            return "SENT", U, 0
        while self.q.send_one(cfg, DEST, post):
            pass
        self.assertEqual(sent, [(ARCHIVE, "", [])])

    def test_disable_pages_suppresses_pending_page(self):
        cfg = replace(CONFIG, page_webhook=True)
        self.q.enqueue(relay.normalize(event("page.created", id=PAGE, access=0), cfg))
        self.q.route_one(cfg, DEST)
        self.q.send_one(CONFIG, DEST, lambda *_: self.fail("page sent while disabled"))
        with self.q.db() as db:
            self.assertEqual(db.execute("SELECT state FROM deliveries").fetchone(), ("SKIPPED",))

    def test_page_baseline_no_backfill(self):
        old = {"id": PAGE, "access": 0, "created_at": "2020-01-01T00:00:00Z"}
        self.q.pages([old], replace(CONFIG, page_poll=True))
        self.assertFalse(self.q.route_one(CONFIG, DEST))
        new = {"id": OTHER, "access": 0,
               "created_at": (datetime.now(timezone.utc) + timedelta(seconds=1)).isoformat()}
        self.q.pages([old, new], replace(CONFIG, page_poll=True))
        self.assertTrue(self.q.route_one(CONFIG, DEST))
        self.q.pages([old, new], replace(CONFIG, page_poll=True))
        self.assertFalse(self.q.route_one(CONFIG, DEST))

    def test_old_newly_visible_page_not_notified(self):
        self.q.pages([], replace(CONFIG, page_poll=True))
        self.q.pages([{"id": PAGE, "access": 0, "created_at": "2020-01-01T00:00:00Z"}], replace(CONFIG, page_poll=True))
        self.assertFalse(self.q.route_one(CONFIG, DEST))

    def test_page_scan_envelope_rejects_incomplete(self):
        with patch.object(relay, "exchange", return_value={"results": []}):
            with self.assertRaises(ValueError):
                relay.fetch_pages(CONFIG)
        with patch.object(relay, "exchange", return_value={"data": [], "total_count": 1}):
            with self.assertRaises(ValueError):
                relay.fetch_pages(CONFIG)

    def test_discord_origin_and_redirect_rejection(self):
        for address in ("http://discord.com/api/webhooks/1/x",
                        "https://discord.com.evil.invalid/api/webhooks/1/x",
                        "https://discord.com/api/webhooks/1/x?thread_id=123"):
            with self.assertRaises(ValueError):
                relay.discord_url(address)
        self.assertTrue(relay.discord_url(ARCHIVE, True).endswith("?wait=true"))

    def test_comment_enrichment_uses_scoped_read(self):
        config = replace(CONFIG, api_key="synthetic-read-only")
        item = relay.normalize(event("issue_comment", id=COMMENT, issue=ISSUE, assignees=[]), config)
        with patch.object(relay, "exchange", return_value={"id": ISSUE, "assignees": [USER],
                                                          "sequence_id": 42}) as exchange:
            enriched = relay.lookup_item(config, item)
        self.assertEqual(enriched["assignees"], [USER])
        self.assertEqual(enriched["sequence"], 42)
        self.assertIn("/api/v1/workspaces/example/projects/", exchange.call_args.args[0])
        self.assertEqual(exchange.call_args.kwargs["headers"], {"X-API-Key": "synthetic-read-only"})

    def test_discord_receipt_and_rate_limit(self):
        payload = relay.embed(CONFIG, relay.normalize(event(), CONFIG), [U])
        with patch.object(relay, "exchange", return_value={"id": U, "mentions": [{"id": U}]}):
            self.assertEqual(relay.post_discord(PERSONAL, payload)[0], "SENT")
        with patch.object(relay, "exchange", return_value={"id": U, "mentions": []}):
            self.assertEqual(relay.post_discord(PERSONAL, payload)[0], "UNKNOWN")
        for status, expected in ((429, "RETRY"), (403, "FAILED"), (500, "UNKNOWN")):
            with patch.object(relay, "exchange",
                              side_effect=HTTPError("https://example.invalid", status, "", {"Retry-After": "5"}, None)):
                self.assertEqual(relay.post_discord(PERSONAL, payload)[0], expected)
        with patch.object(relay, "exchange", side_effect=URLError("timeout")):
            self.assertEqual(relay.post_discord(PERSONAL, payload)[0], "UNKNOWN")

    def test_verified_physical_channels(self):
        def metadata(url):
            hook = url.split("/")[-2]
            return {"type": 1, "id": hook, "channel_id": "100000000000000001"}
        with patch.object(relay, "exchange", side_effect=metadata):
            with self.assertRaises(ValueError):
                relay.verified_destinations(CONFIG)

    def test_http_receiver(self):
        server = HTTPServer(("127.0.0.1", 0), relay.handler(CONFIG, self.q))
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        raw = json.dumps(event()).encode()
        s = hmac.new(CONFIG.secret.encode(), raw, hashlib.sha256).hexdigest()
        def post(signature):
            c = HTTPConnection("127.0.0.1", server.server_port, timeout=2)
            c.request("POST", "/webhooks/plane", raw, {"X-Plane-Signature": signature})
            resp = c.getresponse()
            status = resp.status
            resp.read()
            c.close()
            return status
        self.assertEqual(post("bad"), 401)
        self.assertEqual(post(s), 202)
        self.assertEqual(post(s), 202)
        with self.q.db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM events").fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()
