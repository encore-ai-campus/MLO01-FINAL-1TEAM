import json
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import configure
import relay
from test_relay import ARCHIVE, PERSONAL, U, WS, USER, OTHER, ISSUE, PROJECT, COMMENT, DEST, CONFIG, event


SECOND = "https://discord.com/api/webhooks/3000/synthetic"
SECOND_ID = "123456789012345679"
DESTS = {**DEST, SECOND: "100000000000000003"}
CFG = replace(CONFIG, identifier="TEST", api_key="fixture", include_self=True, personal_details=True,
              ticket_mode="full", names={USER: "하나", OTHER: "둘", WS: "셋"}, states={WS: "To Do"},
              routes={USER: (PERSONAL, U), OTHER: (SECOND, SECOND_ID)})
ENV = {"PLANE_BASE_URL": CFG.base_url, "PLANE_WORKSPACE_SLUG": CFG.slug,
       "PLANE_WORKSPACE_ID": WS, "PLANE_PROJECT_ID": PROJECT, "PLANE_WEBHOOK_SECRET": "test",
       "PLANE_DISCORD_ARCHIVE": ARCHIVE, "PLANE_AUDIENCE_VERIFIED": "yes"}


def metadata(url, **kwargs):
    return {"type": 1, "id": url.split("/")[-2], "channel_id": DESTS[url]}


class RecipientTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.q = relay.Queue(str(Path(tmp.name) / "queue"))
        self.owners = [USER, OTHER, OTHER]
        self.comment = {"id": COMMENT, "workspace": WS, "project": PROJECT, "issue": ISSUE,
                        "comment_html": '<p>Hello <strong>@everyone</strong></p><script>secret</script>'}
        self.sent = {}
        acl = patch.object(relay, "audience_allowed", return_value=True)
        acl.start()
        self.addCleanup(acl.stop)

    def read(self, config, path):
        if path.endswith("/comments/" + COMMENT + "/"):
            return dict(self.comment, actor=WS)
        if path == "project-members-lite/":
            return [{"id": USER, "is_active": True}, {"id": OTHER, "is_active": True}]
        if path != "work-items/" + ISSUE + "/":
            raise ValueError("path")
        return {"id": ISSUE, "project": PROJECT, "workspace": WS, "assignees": self.owners, "state": WS, "priority": "high",
                "sequence_id": 99, "name": "Project title"}

    def post(self, url, msg):
        self.assertNotIn(url, self.sent)
        self.sent[url] = msg
        return "SENT", U, 0

    def deliver(self, raw, after=None):
        with patch.object(relay, "exchange", side_effect=metadata), patch.object(relay, "project_read", self.read):
            item = relay.normalize(raw, CFG)
            self.assertTrue(self.q.enqueue(item))
            self.assertFalse(self.q.enqueue(item))
            self.q.route_one(CFG, DESTS)
            if after is not None:
                self.owners = after
            while self.q.send_one(CFG, DESTS, self.post):
                pass
        self.assertEqual(self.sent[ARCHIVE]["content"], "")
        public = json.dumps(self.sent[ARCHIVE], ensure_ascii=False)
        with self.q.db() as db:
            persisted = db.execute("SELECT payload FROM events").fetchone()[0]
        for word in ("Hello", "Project title", "하나", "둘", "synthetic"):
            self.assertNotIn(word, public)
            self.assertNotIn(word, json.dumps(json.loads(persisted), ensure_ascii=False))

    def test_ticket_to_each_including_author(self):
        self.deliver(event())
        self.assertEqual(set(self.sent), set(DESTS))
        for hook, uid in ((PERSONAL, U), (SECOND, SECOND_ID)):
            message = self.sent[hook]
            self.assertEqual(message["content"], f"<@{uid}>")
            self.assertEqual(message["allowed_mentions"]["users"], [uid])
            card = message["embeds"][0]
            self.assertEqual(card["title"], "TEST-99 | 신규 업무 · Project title")
            fields = {f["name"]: f["value"] for f in card["fields"]}
            self.assertEqual(fields["이벤트"], "신규 업무")
            self.assertIn("KST", fields["발생 일시"])
            self.assertTrue(all(f["inline"] for f in card["fields"][:-1]))
            self.assertEqual(fields["이벤트 발생자"], "둘")
            self.assertEqual(fields["담당자"], "하나, 둘")
            self.assertEqual((fields["상태"], fields["우선순위"]), ("To Do", "high"))
            self.assertIn("[Plane에서 티켓 확인]", fields["원문"])
            self.assertFalse(card["fields"][-1]["inline"])
            self.assertEqual(card["color"], 0x2ECC71)

    def test_comment_to_each_filtered(self):
        self.deliver(event("issue_comment", issue=ISSUE, id=COMMENT, actor=WS, assignees=[]))
        for hook in (PERSONAL, SECOND):
            card = self.sent[hook]["embeds"][0]
            self.assertEqual(card["title"], "TEST-99 | 신규 댓글 · Project title")
            self.assertEqual(card["color"], 0x3498DB)
            fields = {f["name"]: f["value"] for f in card["fields"]}
            self.assertEqual(fields["이벤트"], "신규 댓글")
            self.assertEqual(fields["댓글"], "Hello ＠everyone")
            self.assertEqual(fields["댓글 작성자"], "셋")
            self.assertTrue(card["url"].endswith(f"/issues/{ISSUE}/#comment-{COMMENT}"))
            self.assertIn(card["url"], fields["원문"])
            self.assertEqual(fields["발생 일시"], "2026-01-02 01:00:00 KST")
            self.assertEqual(card["footer"]["text"], "TEAM1 Plane Notifications")
            self.assertNotIn("@everyone", json.dumps(card))

    def check_first_lookup(self, response, held):
        raw = event("issue_comment", issue=ISSUE, id=COMMENT, actor=WS, assignees=[])
        item = relay.normalize(raw, CFG)
        self.q.enqueue(item)
        def read(config, path):
            if path.endswith(f"/{ISSUE}/"):
                if isinstance(response, Exception):
                    raise response
                return response
            return self.read(config, path)
        with patch.object(relay, "project_read", read):
            for t in ([100,105,115,135,225] if isinstance(response, TimeoutError) else [100]):
                with patch.object(relay.time, "time", return_value=t):
                    self.assertTrue(self.q.route_one(CFG, DESTS))
        # API recovery or reassignment after routing must not fan out on restart.
        with patch.object(relay, "project_read", self.read), patch.object(relay, "exchange", side_effect=metadata):
            for _ in range(2):
                self.q = relay.Queue(self.q.path)
                self.assertFalse(self.q.enqueue(item))
                self.assertFalse(self.q.route_one(CFG, DESTS))
                while self.q.send_one(CFG, DESTS, self.post):
                    pass
        self.assertEqual(list(self.sent), [ARCHIVE])
        self.assertEqual(self.sent[ARCHIVE]["allowed_mentions"]["users"], [])
        with self.q.db() as db:
            rows = db.execute("SELECT channel,state,attempts,users FROM deliveries").fetchall()
        expected = [(DESTS[ARCHIVE], "SENT", 1, "[]")]
        if held:
            expected.append(("assignee-lookup", "HELD", 0, "[]"))
        self.assertCountEqual(rows, expected)

    def test_first_lookup_timeout_is_held(self):
        self.check_first_lookup(TimeoutError(), True)

    def test_first_lookup_missing_assignees_is_held(self):
        self.check_first_lookup({"id": ISSUE}, True)

    def test_first_lookup_unassigned_is_not_held(self):
        self.check_first_lookup({"id": ISSUE, "assignees": []}, False)

    def test_summary_never_contains_private_content(self):
        cfg = replace(CFG, personal_details=False)
        item = relay.normalize(event("issue_comment", issue=ISSUE, id=COMMENT, actor=WS, assignees=[]), cfg)
        self.q.enqueue(item)
        with patch.object(relay, "project_read", self.read), patch.object(relay, "exchange", side_effect=metadata):
            self.q.route_one(cfg, DESTS)
            while self.q.send_one(cfg, DESTS, self.post):
                pass
        self.assertEqual(set(self.sent), set(DESTS))
        for message in self.sent.values():
            self.assertNotIn("Project title", json.dumps(message))
            self.assertNotIn("Hello", json.dumps(message))

    def test_reassignment_keeps_other_delivery(self):
        self.deliver(event(), after=[OTHER])
        self.assertEqual(set(self.sent), {ARCHIVE, SECOND})

    def test_unknown_assignee_no_broadcast(self):
        self.owners = [WS]
        self.deliver(event())
        self.assertEqual(set(self.sent), {ARCHIVE})

    def test_bad_comment_scope_omits_preview(self):
        self.comment["issue"] = OTHER
        self.deliver(event("issue_comment", issue=ISSUE, id=COMMENT))
        self.assertNotIn("Hello", json.dumps(self.sent))

    def test_wizard_one_to_one_without_credentials_in_output(self):
        def project(config, path):
            return {"": {"id": PROJECT, "workspace": WS, "identifier": "TEST"},
                    "issues/?per_page=1&fields=id": {"results": []},
                    "work-items/?per_page=1&fields=id": {"results": []},
                    "project-members-lite/": [{"id": USER, "is_active": True, "display_name": "O'Neil"}, {"id": OTHER, "is_active": True, "display_name": "둘"}],
                    "states/": {"results": [{"id": WS, "name": "To Do"}]}}[path]

        with patch.object(configure, "SETTINGS", Path(self.q.path).parent), \
                patch.dict(os.environ, ENV, clear=True), patch("builtins.print") as output, \
                patch("builtins.input", side_effect=["yes", "1 2", U, DESTS[PERSONAL], SECOND_ID, DESTS[SECOND], "details", "expand"]), \
                patch("getpass.getpass", side_effect=["fixture", PERSONAL, SECOND]), \
                patch.object(relay, "project_read", project), patch.object(relay, "exchange", side_effect=metadata):
            content = configure.build()
            self.assertIn("400자", str(output.call_args_list))
            self.assertNotIn("fixture", str(output.call_args_list))
            self.assertNotIn("synthetic", str(output.call_args_list))
            values = {k: v[1:-1] for k, v in (line.split("=", 1) for line in content.splitlines())}
            os.environ.update(values)
            c = relay.Config.from_env()
            self.assertTrue(c.personal_details)
            self.assertEqual((c.ticket_mode, c.include_self), ("off", False))
            self.assertEqual(c.names[USER], "O'Neil")
            self.assertEqual(c.routes, CFG.routes)
            self.assertEqual(relay.verified_destinations(c), DESTS)
            c.expected_channels[PERSONAL] = DESTS[SECOND]
            with self.assertRaises(ValueError):
                relay.verified_destinations(c)

    def test_reject_missing_channel_binding_and_shared_webhook(self):
        for second in (SECOND, PERSONAL):
            routes = {USER: {"webhook_env": "PLANE_DISCORD_A", "discord_id": U, "channel_id": DESTS[PERSONAL]},
                      OTHER: {"webhook_env": "PLANE_DISCORD_B", "discord_id": SECOND_ID}}
            if second == PERSONAL:
                routes[OTHER]["channel_id"] = DESTS[SECOND]
            with patch.dict(os.environ, {**ENV, "PLANE_PERSONAL_DETAILS": "1", "PLANE_API_KEY": "fixture",
                                         "PLANE_DISCORD_A": PERSONAL, "PLANE_DISCORD_B": second,
                                         "PLANE_MEMBER_ROUTES": json.dumps(routes)}, clear=True):
                with self.assertRaises(ValueError):
                    relay.Config.from_env()


class RestoreTests(unittest.TestCase):
    third = "https://discord.com/api/webhooks/4000/synthetic"
    third_channel = "100000000000000004"
    third_id = "123456789012345680"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.active = self.base / "recipients.env"
        self.destinations = {**DESTS, self.third: self.third_channel}
        self.save(self.active, ISSUE, self.third, self.third_id)

    def save(self, path, user, hook, did, identifier="TEST"):
        path.parent.mkdir(exist_ok=True)
        # Old files can use the same numeric variable for different users.
        var = "PLANE_DISCORD_PERSON_1"
        path.write_text(configure.env_text({
            "PLANE_API_KEY": "current" if path == self.active else "unusable-old-key",
            "PLANE_IDENTIFIER": identifier, var: hook, "PLANE_INCLUDE_SELF": "1",
            "PLANE_MEMBER_ROUTES": {user: {"discord_id": did, "webhook_env": var,
                                           "channel_id": self.destinations[hook]}}}))

    def wizard(self, selection, entries=(), secrets=(), confirm="yes", *, base_env=None, expansion="expand"):
        def project(config, path):
            self.assertEqual(config.api_key, "current")
            return {"": {"id": PROJECT, "workspace": WS, "identifier": "TEST"},
                    "work-items/?per_page=1&fields=id": [],
                    "project-members-lite/": [{"id": member, "is_active": True, "display_name": str(n)}
                                 for n, member in enumerate((OTHER, ISSUE, USER))],
                    "states/": []}[path]

        def read(url):
            return {"type": 1, "id": url.split("/")[-2], "channel_id": self.destinations[url]}

        with patch.object(configure, "SETTINGS", self.base), patch.dict(os.environ, {**ENV, **(base_env or {})}, clear=True), \
                patch("builtins.input", side_effect=["yes", selection, *entries, confirm, expansion]) as prompts, \
                patch("getpass.getpass", side_effect=["", *secrets]), patch("builtins.print") as logs, \
                patch.object(relay, "project_read", project), patch.object(relay, "exchange", side_effect=read):
            text = configure.build()
            self.screen = "\n".join(" ".join(map(str, call.args)) for call in logs.call_args_list)
            self.prompts = [call.args[0] for call in prompts.call_args_list]
            self.assertNotIn("synthetic", str(logs.call_args_list))
            self.assertNotIn("unusable-old-key", text)
            self.active.write_text(text)
            return relay.Config.from_env()

    def test_three_one_person_files_and_reordered_list(self):
        for folder in ("previous.a", "previous.b"):
            self.save(self.base / folder / "recipients.env", USER, PERSONAL, U)
        self.save(self.base / "previous.c/recipients.env", OTHER, SECOND, SECOND_ID)
        cfg = self.wizard("restore 3 1 2")
        self.assertEqual(cfg.routes, {USER: (PERSONAL, U), OTHER: (SECOND, SECOND_ID),
                                      ISSUE: (self.third, self.third_id)})
        self.assertEqual(self.wizard("restore 1 2 3").routes, cfg.routes)
        routes = relay.personal_routes(cfg, {"kind": "comment", "actor": OTHER, "assignees": [USER]},
                                       self.destinations)
        self.assertEqual(routes, {DESTS[PERSONAL]: {USER: U}})

    def test_incremental_then_explicit_replace(self):
        self.wizard("3", [U, DESTS[PERSONAL]], [PERSONAL])
        cfg = self.wizard("1", [SECOND_ID, DESTS[SECOND]], [SECOND])
        self.assertEqual(set(cfg.routes), {USER, OTHER, ISSUE})
        self.assertEqual(set(self.wizard("replace 3", [U, DESTS[PERSONAL]], [PERSONAL]).routes), {USER})

    def policy(self, **values):
        current = configure.saved_values(self.active)
        for key in ("PLANE_TICKET_MODE", "PLANE_INCLUDE_SELF"):
            current.pop(key, None)
        self.active.write_text(configure.env_text({**current, **values}))

    def test_missing_both_defaults_stay_off_after_add(self):
        self.policy()
        cfg = self.wizard("3", [U, DESTS[PERSONAL]], [PERSONAL])
        self.assertEqual((cfg.ticket_mode, cfg.include_self), ("off", False))
        self.assertIsNone(relay.normalize(event(), cfg))

    def test_recipient_wizard_does_not_enable_archive_details(self):
        self.policy(PLANE_ARCHIVE_DETAILS="0")
        cfg = self.wizard("3", [U, DESTS[PERSONAL]], [PERSONAL], base_env={"PLANE_ARCHIVE_DETAILS": "1"})
        self.assertFalse(cfg.archive_details)
        self.assertEqual(configure.saved_values(self.active)["PLANE_ARCHIVE_DETAILS"], "0")

    def test_replace_inherits_relay_policy(self):
        env = {"PLANE_TICKET_MODE": "archive", "PLANE_INCLUDE_SELF": "0"}
        self.policy()
        cfg = self.wizard("replace 3", [U, DESTS[PERSONAL]], [PERSONAL], base_env=env)
        self.assertEqual((cfg.ticket_mode, cfg.include_self), ("archive", False))
        self.assertEqual(set(cfg.routes), {USER})

    def test_restore_ignores_backed_up_ticket_scope(self):
        self.policy(PLANE_TICKET_MODE="off")
        backup = self.base / "previous.a/recipients.env"
        self.save(backup, USER, PERSONAL, U)
        with backup.open("a") as f:
            f.write("PLANE_TICKET_MODE='full'\n")
        cfg = self.wizard("restore 3", base_env={"PLANE_TICKET_MODE":"full", "PLANE_INCLUDE_SELF":"0"})
        self.assertEqual((cfg.ticket_mode, cfg.include_self), ("off", False))

    def test_independent_precedence_preserves_explicit_full_and_zero(self):
        self.policy(PLANE_TICKET_MODE="full", PLANE_INCLUDE_SELF="0",
                    PLANE_PERSONAL_DETAILS="1", PLANE_LONG_COMMENTS="1")
        cfg = self.wizard("3", [U, DESTS[PERSONAL]], [PERSONAL],
                          base_env={"PLANE_TICKET_MODE":"off", "PLANE_INCLUDE_SELF":"1"})
        self.assertEqual((cfg.ticket_mode, cfg.include_self), ("full", False))
        for label in ("PLANE_TICKET_MODE=full", "PLANE_INCLUDE_SELF=0", "PLANE_PERSONAL_DETAILS=1",
                      "3200", "댓글 작성자 제외", "전체 개인 채널"):
            self.assertIn(label, self.screen)
        self.assertIn("expand", self.prompts[-1])

    def test_missing_ticket_mode_only_and_explicit_self(self):
        self.policy(PLANE_INCLUDE_SELF="1")
        cfg = self.wizard("restore 2", base_env={"PLANE_TICKET_MODE":"archive", "PLANE_INCLUDE_SELF":"0"})
        self.assertEqual((cfg.ticket_mode, cfg.include_self), ("archive", True))
        self.assertNotIn("expand", self.prompts[-1])

    def test_invalid_policy_aborts_without_writing(self):
        for key, bad in (("PLANE_TICKET_MODE","FULL"), ("PLANE_TICKET_MODE",""),
                         ("PLANE_INCLUDE_SELF","true"), ("PLANE_INCLUDE_SELF","2"),
                         ("PLANE_LONG_COMMENTS","on"), ("PLANE_PERSONAL_DETAILS","")):
            for in_file in (True, False):
                with self.subTest(key=key, value=bad, recipients=in_file):
                    self.policy(**({key: bad} if in_file else {}))
                    before = self.active.read_bytes()
                    with self.assertRaises((SystemExit, ValueError)):
                        self.wizard("restore 2", base_env={} if in_file else {key: bad})
                    self.assertEqual(before, self.active.read_bytes())
                    self.assertFalse((self.base / "recipients.env.next").exists())

    def test_expand_cancel_for_new_and_changed_destinations(self):
        self.policy(PLANE_TICKET_MODE="full", PLANE_INCLUDE_SELF="1")
        before = self.active.read_bytes()
        for selection in ("3", "replace 2"):
            with self.subTest(selection=selection), self.assertRaises(SystemExit):
                self.wizard(selection, [U, DESTS[PERSONAL]], [PERSONAL], expansion="yes")
            self.assertEqual(self.active.read_bytes(), before)

    def test_relay_full_is_not_disabled_by_missing_recipients_keys(self):
        self.policy()
        cfg = self.wizard("restore 2", base_env={"PLANE_TICKET_MODE":"full", "PLANE_INCLUDE_SELF":"1"})
        self.assertEqual((cfg.ticket_mode, cfg.include_self), ("full", True))

    def test_cancel_restore_preserves_explicit_off_and_active_file(self):
        self.policy(PLANE_TICKET_MODE="off", PLANE_INCLUDE_SELF="0")
        self.save(self.base / "previous.a/recipients.env", USER, PERSONAL, U)
        original = self.active.read_bytes()
        for answer in ("", "no", "details"):
            with self.subTest(answer=answer), self.assertRaises(SystemExit):
                self.wizard("restore 3", confirm="details", expansion=answer)
            self.assertEqual(self.active.read_bytes(), original)
            self.assertFalse((self.base / "recipients.env.next").exists())

    def test_first_registration_defaults_and_expansion_confirmation(self):
        self.active.unlink()
        for approval in ("no", "expand"):
            with self.subTest(approval=approval):
                kwargs = dict(entries=[U, DESTS[PERSONAL]], secrets=[PERSONAL],
                              base_env={"PLANE_API_KEY": "current"}, expansion=approval)
                if approval == "no":
                    with self.assertRaises(SystemExit):
                        self.wizard("3", **kwargs)
                    self.assertFalse(self.active.exists())
                else:
                    cfg = self.wizard("3", **kwargs)
                    self.assertEqual((cfg.ticket_mode, cfg.include_self, cfg.personal_details,
                                      cfg.long_comments), ("off", False, False, False))
                    self.assertIn("400자", self.screen)

    def test_details_preserved_for_add_and_restore(self):
        for value in ("0", "1"):
            with self.subTest(details=value):
                self.save(self.active, ISSUE, self.third, self.third_id)
                with self.active.open("a") as stream:
                    stream.write(configure.env_text({"PLANE_PERSONAL_DETAILS": value}))
                self.save(self.base / "previous.a/recipients.env", OTHER, SECOND, SECOND_ID)
                added = self.wizard("3", [U, DESTS[PERSONAL]], [PERSONAL])
                restored = self.wizard("restore 1")
                self.assertEqual(added.personal_details, value == "1")
                self.assertEqual(restored.personal_details, value == "1")
                self.assertEqual(set(restored.routes), {USER, OTHER, ISSUE})

    def test_default_summary_and_explicit_opt_in(self):
        self.save(self.base / "previous.a/recipients.env", USER, PERSONAL, U)
        self.assertFalse(self.wizard("restore 3").personal_details)
        before = self.active.read_bytes()
        with self.assertRaises(SystemExit):
            self.wizard("restore 3", confirm="no")
        self.assertEqual(before, self.active.read_bytes())
        self.assertTrue(self.wizard("restore 3", confirm="details").personal_details)

    def test_conflicting_or_foreign_backups_require_manual_input(self):
        self.save(self.base / "previous.a/recipients.env", USER, PERSONAL, U)
        self.save(self.base / "previous.b/recipients.env", USER, SECOND, SECOND_ID)
        self.save(self.base / "previous.c/recipients.env", OTHER, SECOND, SECOND_ID, "OTHER")
        cfg = self.wizard("restore 1 3", [SECOND_ID, DESTS[SECOND], U, DESTS[PERSONAL]], [SECOND, PERSONAL])
        self.assertEqual(cfg.routes[USER], (PERSONAL, U))
        self.assertEqual(cfg.routes[OTHER], (SECOND, SECOND_ID))

    def test_cancel_and_duplicate_preserve_active(self):
        original = self.active.read_bytes()
        self.save(self.base / "previous.a/recipients.env", USER, PERSONAL, U)
        with self.assertRaises(SystemExit):
            self.wizard("restore 3", confirm="no")
        self.save(self.base / "previous.b/recipients.env", OTHER, PERSONAL, U)
        with self.assertRaises(SystemExit):
            self.wizard("restore 1 3")
        self.assertEqual(original, self.active.read_bytes())


def mention(uid, kind="user_mention"):
    return f'<mention-component entity_name="{kind}" entity_identifier="{uid}"></mention-component>'


class MentionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.q = relay.Queue(str(Path(tmp.name) / "queue"))
        self.owners = [USER]
        self.members = [{"id": USER, "is_active": True, "last_name": "하", "first_name": "나"},
                        {"id": OTHER, "is_active": True, "last_name": "둘", "display_name": "tester42"}]
        self.detail = {"id": COMMENT, "workspace": WS, "project": PROJECT, "issue": ISSUE}
        self.outputs = {}
        self.cfg = CFG
        for obj in (patch.object(relay, "audience_allowed", return_value=True),
                    patch.object(relay, "exchange", side_effect=metadata),
                    patch.object(relay, "project_read", side_effect=self.read)):
            obj.start()
            self.addCleanup(obj.stop)

    def read(self, config, path):
        if path == "project-members-lite/":
            return self.members
        if path == f"work-items/{ISSUE}/comments/{COMMENT}/":
            return self.detail
        if path == f"work-items/{ISSUE}/":
            return {"id": ISSUE, "project": PROJECT, "workspace": WS, "assignees": self.owners}
        raise ValueError("Unexpected API path")

    def queue(self, author=WS, html=None, webhook=True, webhook_html=None):
        html = mention(OTHER) if html is None else html
        self.detail.update(comment_html=html, actor=author)
        raw = event("issue_comment", id=COMMENT, issue=ISSUE, actor=author, created_by=author, assignees=[])
        if webhook:
            raw["data"]["comment_html"] = html if webhook_html is None else webhook_html
        item = relay.normalize(raw, self.cfg)
        self.assertTrue(self.q.enqueue(item))
        self.assertFalse(self.q.enqueue(item))
        self.q.route_one(self.cfg, DESTS)
        with self.q.db() as db:
            payload = db.execute("SELECT payload FROM events").fetchone()[0]
            self.assertNotIn("mention-component", payload)
            self.assertNotIn("SECRET", payload)

    def send(self, expected):
        def post(url, msg):
            self.assertNotIn(url, self.outputs)
            self.outputs[url] = msg
            self.assertEqual(msg["allowed_mentions"]["users"], {ARCHIVE: [], PERSONAL: [U], SECOND: [SECOND_ID]}[url])
            return "SENT", U, 0
        while self.q.send_one(self.cfg, DESTS, post):
            pass
        self.assertEqual(set(self.outputs), {ARCHIVE, *expected})
        self.assertNotIn("SECRET", json.dumps(self.outputs[ARCHIVE]))

    def test_owner_writes_only_mentioned_gets_ping(self):
        self.queue(USER, mention(USER) + mention(OTHER))
        self.send([SECOND])

    def test_third_person_writes_union_and_dedup(self):
        self.queue(WS, mention(USER) + mention(OTHER) * 2 + " 일반 메모")
        self.send([PERSONAL, SECOND])
        self.assertIn("＠둘", json.dumps(self.outputs[SECOND], ensure_ascii=False))

    def test_unassigned_multiple_mentions_api_fallback(self):
        self.owners = []
        self.queue(WS, mention(USER) + mention(OTHER), webhook=False)
        self.send([PERSONAL, SECOND])

    def test_partial_official_mentions(self):
        self.owners = []
        self.queue(WS, mention(USER) + mention(OTHER), webhook_html=mention(USER))
        self.send([PERSONAL, SECOND])

    def test_partial_official_and_text_mentions(self):
        self.owners = []
        self.queue(WS, mention(USER) + "<p>@둘</p>", webhook_html=mention(USER))
        self.send([PERSONAL, SECOND])

    def test_partial_mentions_exclude_author(self):
        self.owners = []
        self.queue(USER, mention(USER) + mention(OTHER), webhook_html=mention(USER))
        self.send([SECOND])

    def test_partial_mentions_never_expand_from_edit(self):
        self.owners = []
        self.detail["edited_at"] = "2026-01-01T16:00:05Z"
        self.queue(WS, mention(USER) + mention(OTHER) + "<p>@둘</p>", webhook_html=mention(USER))
        self.send([PERSONAL])

    def test_no_self_even_with_old_include_self_setting(self):
        self.queue(USER, "내가 남긴 댓글")
        self.send([])

    def test_ignore_partial_project_and_unmapped_mentions(self):
        self.queue(WS, "@둘extra <@123456789012345679> " + mention(OTHER, "issue_mention")
                   + mention("invalid") + mention(PROJECT) + "<script>" + mention(OTHER) + "</script>")
        self.send([PERSONAL])

    def test_membership_and_comment_scope_required(self):
        self.queue()
        self.members[1]["is_active"] = False
        self.send([PERSONAL])

    def test_wrong_project_holds_mention_only(self):
        self.queue()
        self.detail["project"] = OTHER
        self.send([])  # No original in scope, so also hold owner details.

    def test_removed_mention_after_429_rechecked(self):
        self.queue(USER)
        self.q.send_one(CFG, DESTS, lambda url, msg: ("SENT", U, 0))
        self.q.send_one(CFG, DESTS, lambda url, msg: ("RETRY", "", 0))
        self.detail["comment_html"] = "수정"
        self.q = relay.Queue(self.q.path)
        self.assertTrue(self.q.send_one(CFG, DESTS, lambda *_: self.fail("stale mention")))
        with self.q.db() as db:
            self.assertEqual(db.execute("SELECT state FROM deliveries ORDER BY rowid").fetchall(),
                             [("SENT",), ("HELD",)])

    def test_unverified_author_archive_only(self):
        self.queue(None)
        self.send([])

    def test_mentions_without_detail_mode_are_still_verified(self):
        self.cfg = replace(CFG, personal_details=False)
        self.queue(WS, mention(OTHER) + " SECRET")
        self.send([PERSONAL, SECOND])
        self.assertNotIn("SECRET", json.dumps(self.outputs[SECOND]))

    def test_stripped_webhook_recovers_mention_even_when_owner_is_author(self):
        self.queue(USER, mention(OTHER) + " SECRET", webhook_html="<p>@둘 SECRET</p>")
        self.send([SECOND])

    def test_empty_html_recovers_recipient_for_third_party(self):
        self.queue(WS, mention(OTHER), webhook_html="")
        self.send([PERSONAL, SECOND])

    def test_pasted_name(self):
        self.queue(USER, "<p>@둘 SECRET</p>")
        self.send([SECOND])

    def test_pasted_handle_in_first_paragraph(self):
        self.queue(USER, "<p>@tester42</p><p>SECRET</p>")
        with self.q.db() as db:
            self.assertNotIn("tester42", db.execute("SELECT payload FROM events").fetchone()[0])
        self.send([SECOND])

    def test_mixed_mentions_with_owner_and_self(self):
        self.owners = []
        self.queue(WS, mention(USER) + "@하나, @tester42 @둘.")
        self.send([PERSONAL, SECOND])

    def test_same_person_formal_and_pasted_once(self):
        self.queue(USER, mention(OTHER) + "<p>@둘 @tester42 @하나</p>")
        self.send([SECOND])

    def test_explicit_alias_and_split_text(self):
        self.cfg = replace(CFG, aliases={"테스터": OTHER})
        self.queue(USER, "<p>@테<strong>스터</strong> 확인</p>", webhook=False)
        self.send([SECOND])

    def test_ambiguous_name_even_with_unregistered_member(self):
        self.members.append({"member": {"id": WS, "display_name": "둘"}})
        self.queue(USER, "@둘")
        self.send([])

    def test_renamed_handle_before_send(self):
        self.queue(USER, "@tester42")
        self.members[1]["display_name"] = "different"
        self.send([])

    def test_ignored_addresses_links_code_quotes_and_substrings(self):
        fragment = """a@tester42.org xyz@둘 @둘님 @tester42.dev @tester42-suffix
            <a href="@둘">@둘</a> <code>@둘</code> <pre>@둘</pre> <blockquote>@둘</blockquote>
            <strong title="@둘">hello</strong> https://example.invalid/@둘 `@둘` @everyone @here"""
        self.assertEqual(relay.parse_comment(fragment).tokens, {"둘님", "tester42.dev", "tester42-suffix"})
        self.queue(USER, fragment)
        self.send([])

    def test_mention_label_cannot_override_official_id(self):
        self.queue(USER, mention(USER).replace("</mention-component>", "@둘</mention-component>"))
        self.send([])

    def test_partial_directory_suppresses_text_only(self):
        self.cfg = replace(CFG, personal_details=False)
        self.members = {"results": self.members, "next_page_results": True}
        self.queue(WS, "@둘")
        self.send([])  # Incomplete membership also holds owner summaries.

    def test_alias_upgrade_preserves_routes_and_rejects_conflicts(self):
        base = Path(self.q.path).parent
        path = base / "recipients.env"
        path.write_text(configure.env_text({"PLANE_IDENTIFIER": "TEST", "PLANE_MEMBER_ROUTES": "{}"}))
        with patch.object(configure, "SETTINGS", base), patch.object(relay.Config, "from_env", return_value=CFG):
            text = configure.upgrade_aliases(["테스터=둘"])
            with self.assertRaises(SystemExit):
                configure.upgrade_aliases(["하나=둘"])
            with self.assertRaises(SystemExit):
                configure.upgrade_aliases(["테스터=셋"])
            self.assertNotIn("PLANE_TEXT_ALIASES", path.read_text())
            path.write_text(text)
            updated = configure.saved_values(path)
            self.assertEqual(json.loads(updated["PLANE_TEXT_ALIASES"]), {"테스터": OTHER})
            self.assertEqual(updated["PLANE_MEMBER_ROUTES"], "{}")

    def test_read_only_preview_before_and_after(self):
        self.queue(USER, "<p>@tester42</p><p>SECRET</p>")
        cfg = replace(CFG, expected_channels=DESTS)
        with self.q.db() as db:
            db.execute("UPDATE deliveries SET state='SENDING'")
        before = Path(self.q.path).read_bytes()
        with patch.dict(os.environ, PLANE_STATE_DB=self.q.path), patch.object(
                relay.Config, "from_env", return_value=cfg), patch("builtins.print") as out, patch.object(
                relay, "exchange", side_effect=AssertionError("unexpected Discord connection")):
            relay.preview_comment(42, "2026-01-02 01:00:00")
            out.assert_any_call("개인 수신 예정", "둘")
            with self.assertRaises(SystemExit):
                relay.preview_comment(42, "2026-01-02 01:00:01")
        self.assertEqual(before, Path(self.q.path).read_bytes())

    def test_do_not_recover_from_edited_comment(self):
        self.detail["edited_at"] = "2026-01-01T16:00:05Z"
        self.queue(USER, mention(OTHER), webhook_html="")
        self.send([])

    def test_no_recovery_from_other_issue(self):
        self.detail["issue"] = WS
        self.queue(USER, mention(OTHER), webhook_html="")
        self.send([])


class CardTests(unittest.TestCase):
    def render(self, html, *, long=False, title="Title"):
        cfg = replace(CFG, long_comments=long)
        ev = relay.normalize(event("issue_comment", issue=ISSUE, id=COMMENT, actor=WS), cfg)
        data = dict(issue=ISSUE, id=COMMENT, project=PROJECT, workspace=WS, actor=WS, comment_html=html)
        with patch.object(relay, "project_read", return_value=data):
            details = relay.private_details(cfg, ev)
        card = relay.detail_embed(cfg, ev, [U], {"name": title}, details)["embeds"][0]
        fields = card["fields"]
        self.assertTrue(all(relay.units(f["value"]) <= 1024 for f in fields))
        body = "".join(f["value"] for f in fields if f["name"].split(" · ")[0] == "댓글")
        return body, fields[-1]["value"]

    def test_preserve_paragraphs_lists_and_breaks(self):
        card = self.render('<p>가<br>나</p><p>다</p><ol start="3"><li><p>넷</p></li><li>끝</li></ol>')
        self.assertIn("가\n나\n\n다\n\n3. 넷\n4. 끝", card[0])

    def test_short_default_and_long_opt_in(self):
        html = "<p>" + "확인 " * 200 + "마지막</p>"
        short, short_link = self.render(html)
        self.assertNotIn("마지막", short)
        self.assertTrue(short.endswith("…"))
        self.assertIn("[Plane에서 댓글 전체 확인]", short_link)
        long, long_link = self.render(html, long=True)
        self.assertIn("마지막", long)
        self.assertIn("[Plane에서 댓글 확인]", long_link)

    def test_unicode_budget_includes_link(self):
        body, link = self.render("🌕" * 3500, long=True, title="📌" * 200)
        self.assertLessEqual(relay.units(body + link), 4096)
        self.assertNotIn("�", body)
        self.assertTrue(body.endswith("…"))
        self.assertIn("[Plane에서 댓글 전체 확인]", link)

    def test_exact_utf16_limits_and_split_surrogate(self):
        for long, limit in ((False, 400), (True, 3200)):
            for offset in (-1, 0, 1):
                with self.subTest(long=long, offset=offset):
                    text = "가" * (limit - 2 + offset) + "🌕"
                    excerpt, link = self.render(text, long=long)
                    self.assertEqual(excerpt, text if offset <= 0 else "가" * (limit - 1) + "…")
                    self.assertEqual("댓글 전체 확인" in link, offset > 0)
                    self.assertLessEqual(len(excerpt.encode("utf-16-le")) // 2, limit)
            split, link = self.render("가" * (limit - 2) + "🌕끝", long=long)
            self.assertEqual(split, "가" * (limit - 2) + "…")
            self.assertIn("[Plane에서 댓글 전체 확인]", link)
            self.assertNotIn("�", split)

    def test_display_mention_once_and_neutralize_injected_format(self):
        html = mention(USER).replace("</mention-component>", "@duplicate</mention-component>")
        body, _ = self.render(html + "<p>@everyone https://invalid.example/secret <b>**text**</b></p>")
        self.assertIn("＠하나", body)
        for word in ("duplicate", "@everyone", "secret", "**text**"):
            self.assertNotIn(word, body)

    def test_page_is_summary_only(self):
        ev = dict(kind="page", item=ISSUE, time=("2026-01-01 10:10:10 KST", "감지 일시"))
        msg = relay.embed(CFG, ev, [U])
        self.assertEqual(msg["allowed_mentions"]["users"], [])
        card = msg["embeds"][0]
        self.assertEqual(card["color"], 0x2ECC71)
        self.assertIn("Plane에서 페이지 확인", card["fields"][-1]["value"])
        self.assertEqual("감지 일시", card["fields"][1]["name"])

    def test_length_option_preserves_existing_routes_and_detail_choice(self):
        with tempfile.TemporaryDirectory() as t, patch.object(configure, "SETTINGS", Path(t)):
            path = Path(t) / "recipients.env"
            original = configure.env_text({"PLANE_IDENTIFIER": "TEST", "PLANE_MEMBER_ROUTES": "{}",
                                            "PLANE_PERSONAL_DETAILS": "1"})
            path.write_text(original)
            with patch.object(relay.Config, "from_env", return_value=CFG):
                self.assertEqual(configure.upgrade_aliases(["--long-comments"]), original + "PLANE_LONG_COMMENTS='1'\n")
                self.assertEqual(configure.upgrade_aliases(["--short-comments"]), original + "PLANE_LONG_COMMENTS='0'\n")
            with patch.object(relay.Config, "from_env", return_value=replace(CFG, personal_details=False)):
                with self.assertRaises(SystemExit):
                    configure.upgrade_aliases(["--long-comments"])
            self.assertEqual(path.read_text(), original)
