"""Isolated synthetic directory and local durable job journal. No service access."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date, timedelta
from io import BytesIO
from pathlib import Path
import ssl
import tempfile
import unittest
from uuid import uuid4

from ad_worker.journal import Journal, Stale
from ad_worker.policy import Access, Company, Decision, DEPARTMENTS, access_gate
from ad_worker.transport import _upgrade, check_role_mount, context
from ad_worker.worker import Entry, Worker


class SyntheticDirectory:
    def __init__(self):
        self.entries = {}
        self.actions = []
        self.free = self.authorized = self.may_enable = True
        self.failure = self.read_error = None

    def current(self, decision):
        return self.authorized

    def ready(self, decision):
        return self.may_enable

    def identifiers_free(self, decision, upn):
        if self.read_error:
            raise self.read_error
        return self.free and not any(d.login == decision.login or d.employee == decision.employee
                                     for d in self.entries.values())

    def log(self, step):
        self.actions.append(step)
        if step == self.failure:
            raise TimeoutError("sensitive failure detail")

    def create_disabled(self, d, ou, upn):
        self.upn = upn
        identity = uuid4()
        self.entries[identity] = Entry(identity, d.company, d.user, d.login, d.employee,
                                       ou, frozenset(), False, False, True)
        self.log("create")
        return identity

    def read(self, guid):
        return self.entries[guid]

    def enabled(self, guid, value):
        self.entries[guid] = replace(self.read(guid), enabled=value)
        self.log("enable" if value else "disable")

    def membership(self, guid, group, add):
        obj = self.read(guid)
        self.entries[guid] = replace(obj, groups=obj.groups | {group} if add else obj.groups - {group})
        self.log("grant" if add else "revoke")

    def initialize_and_require_change(self, guid):
        if self.read(guid).enabled:
            raise AssertionError("reset on an enabled account")
        self.entries[guid] = replace(self.read(guid), must_change=True)
        self.log("initialize")


class TestWorker(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)/"pilot.db"
        self.now = 100
        self.j = Journal(self.path, lambda: self.now)
        self.company = Company(uuid4(), "ad", "example.invalid",
                               tuple((dept, uuid4(), uuid4()) for dept in DEPARTMENTS), uuid4())
        self.port = SyntheticDirectory()
        self.worker = Worker(self.company, self.port, self.j)
        self.d = Decision(self.company.key, uuid4(), uuid4(), 1, "join", "pilot-1", "SYN1",
                          "ENG", uuid4(), uuid4(), True, 1)

    def next(self, action, version=2, **kw):
        return replace(self.d, request=uuid4(), version=version, action=action, **kw)

    def join(self):
        self.assertEqual(self.worker.process(self.d), "succeeded")
        return next(iter(self.port.entries))

    def test_order_first_use_and_restart(self):
        g = self.join()
        self.assertEqual(self.port.actions, ["create", "grant", "initialize", "enable"])
        self.assertTrue(self.port.read(g).must_change)
        self.assertEqual(self.port.upn, "pilot-1@example.invalid")
        self.assertEqual(Worker(self.company, self.port, Journal(self.path)).process(self.d), "succeeded")
        self.assertEqual(len(self.port.actions), 4)

    def test_department_routes(self):
        for index, (code, ou, group) in enumerate(self.company.routes):
            req = replace(self.d, request=uuid4(), user=uuid4(), department=code,
                          login=f"synthetic{index}", employee=f"E{index}")
            self.assertEqual(self.worker.process(req), "succeeded")
            entry = next(e for e in self.port.entries.values() if e.user == req.user)
            self.assertEqual((entry.ou, entry.groups), (ou, {group}))

    def test_denial_and_boundaries(self):
        for changes in [dict(approved=False), dict(proposer=self.d.approver), dict(company=uuid4()),
                        dict(login="x"*21), dict(employee="y"*17), dict(department="COMMON"),
                        dict(department="Denied"), dict(login="a@b"), dict(action="delete")]:
            with self.assertRaises(ValueError):
                self.worker.process(replace(self.d, **changes))
        local = Worker(replace(self.company, mode="local"), self.port, self.j)
        with self.assertRaises(ValueError):
            local.process(self.d)
        with self.assertRaises(ValueError):
            replace(self.company, pilot=False)
        self.assertEqual(self.port.actions, [])
        self.assertEqual(self.worker.process(replace(self.d, login="x"*20, employee="E"*16)), "succeeded")

    def test_interleaved_claims(self):
        with ThreadPoolExecutor(4) as pool:
            results = list(pool.map(self.worker.process, [self.d]*12))
        self.assertTrue(set(results) <= {"succeeded", "busy"})
        self.assertEqual(self.port.actions.count("create"), 1)
        self.assertEqual(self.port.actions.count("initialize"), 1)

    def test_conflicting_identifiers(self):
        self.join()
        for kw in [dict(login="different"), dict(employee="E2")]:
            another = replace(self.d, user=uuid4(), request=uuid4(), **kw)
            self.assertEqual(self.worker.process(another), "manual_review")
        self.assertEqual(self.worker.process(replace(self.d, department="HR")), "manual_review")
        self.assertEqual(len(self.port.entries), 1)

    def test_lease_fencing(self):
        _, original = self.j.claim(self.d)
        self.now += 95
        _, replacement = self.j.claim(self.d)
        with self.assertRaises(Stale):
            self.j.intent(self.d.key, original, "enable")
        self.assertNotEqual(original, replacement)

    def test_uncertain_write_after_crash(self):
        _, token = self.j.claim(self.d)
        self.j.intent(self.d.key, token, "create_disabled")
        self.now += 95
        self.assertEqual(self.worker.process(self.d), "manual_review")
        self.assertEqual(self.worker.process(self.next("join")), "manual_review")
        self.assertFalse(self.port.actions)

    def test_ambiguous_password_reply_is_not_retried(self):
        self.port.failure = "initialize"
        for _ in range(2):
            self.assertEqual(self.worker.process(self.d), "manual_review")
        self.assertEqual(self.port.actions.count("initialize"), 1)
        self.assertFalse(next(iter(self.port.entries.values())).enabled)
        with self.j.tx() as db:
            audit = [r[0] for r in db.execute("SELECT event FROM audit ORDER BY sequence")]
        self.assertIn("start_require_change", audit)
        self.assertNotIn("sensitive failure detail", repr(audit))

    def test_creation_reply_lost(self):
        self.port.failure = "create"
        self.assertEqual(self.worker.process(self.d), "manual_review")
        self.assertEqual(self.worker.process(self.d), "manual_review")
        self.assertEqual(len(self.port.entries), 1)

    def test_backoff(self):
        self.port.read_error = TimeoutError()
        for _ in range(3):
            self.assertEqual(self.worker.process(self.d), "retry_wait")
            self.assertEqual(self.worker.process(self.d), "retry_wait")
            self.now += 650
        self.assertEqual(self.worker.process(self.d), "manual_review")

    def test_transient_recovery(self):
        self.port.read_error = ConnectionError()
        self.assertEqual(self.worker.process(self.d), "retry_wait")
        self.now += 45
        self.port.read_error = None
        self.join()

    def test_tls_failure_stops(self):
        self.port.read_error = ssl.SSLCertVerificationError()
        self.assertEqual(self.worker.process(self.d), "manual_review")
        self.assertFalse(self.port.actions)

    def test_activation_gate(self):
        self.port.may_enable = False
        self.assertEqual(self.worker.process(self.d), "manual_review")
        self.assertNotIn("enable", self.port.actions)

    def test_stale_approval(self):
        self.port.authorized = False
        self.assertEqual(self.worker.process(self.d), "manual_review")
        self.assertFalse(self.port.actions)

    def test_retry_cannot_undo_admin_disable(self):
        original = self.port.read

        def interrupted(guid):
            if original(guid).enabled:
                raise ConnectionError()
            return original(guid)

        self.port.read = interrupted
        self.assertEqual(self.worker.process(self.d), "retry_wait")
        self.port.read = original
        guid = next(iter(self.port.entries))
        self.port.enabled(guid, False)
        self.now += 45
        self.assertEqual(self.worker.process(self.d), "manual_review")
        self.assertEqual(self.port.actions.count("enable"), 1)
        self.assertFalse(original(guid).enabled)

    def test_group_reply_lost_is_not_repeated(self):
        self.port.failure = "grant"
        for _ in range(2):
            self.assertEqual(self.worker.process(self.d), "manual_review")
        self.assertEqual(self.port.actions, ["create", "grant"])
        self.assertFalse(next(iter(self.port.entries.values())).enabled)

    def test_transfer_uses_external_move_and_preserves_nonmanaged(self):
        g = self.join()
        extra = uuid4()
        self.port.entries[g] = replace(self.port.read(g), groups=self.port.read(g).groups | {extra})
        move = self.next("change", department="HR")
        self.assertEqual(self.worker.process(move), "awaiting_move")
        self.assertFalse(self.port.read(g).enabled)
        self.assertEqual(self.port.read(g).groups, {extra})
        ou, group = self.company.route("HR")
        self.port.entries[g] = replace(self.port.read(g), ou=ou)
        self.assertEqual(self.worker.process(move), "succeeded")
        self.assertEqual(self.port.read(g).groups, {extra, group})
        self.assertEqual(self.port.actions.count("initialize"), 1)

    def test_retire_rehire_guid(self):
        g = self.join()
        retirement = self.next("retire")
        self.assertEqual(self.worker.process(retirement), "awaiting_move")
        self.assertFalse(self.port.read(g).enabled)
        self.assertFalse(self.port.read(g).groups)
        self.port.entries[g] = replace(self.port.read(g), ou=self.company.retired)
        self.assertEqual(self.worker.process(retirement), "succeeded")
        self.assertEqual(self.worker.process(self.d), "superseded")
        self.assertEqual(self.worker.process(self.next("rehire", 3, employee="E2")), "manual_review")
        rehire = self.next("rehire", 4)
        self.assertEqual(self.worker.process(rehire), "awaiting_move")
        self.port.entries[g] = replace(self.port.read(g), ou=self.company.route("ENG")[0])
        self.assertEqual(self.worker.process(rehire), "succeeded")
        self.assertEqual(list(self.port.entries), [g])
        self.assertTrue(self.port.read(g).enabled)

    def test_disabled_user_cannot_be_enabled_by_transfer(self):
        g = self.join()
        self.assertEqual(self.worker.process(self.next("disable")), "succeeded")
        self.assertEqual(self.worker.process(self.next("change", 3)), "manual_review")
        self.assertFalse(self.port.read(g).enabled)

    def test_privileged_or_unmanaged_account(self):
        g = self.join()
        self.port.entries[g] = replace(self.port.read(g), managed_ordinary_user=False)
        self.assertEqual(self.worker.process(self.next("disable")), "manual_review")
        self.assertTrue(self.port.read(g).enabled)

    def test_access_gate(self):
        today, g = date(2026, 12, 15), uuid4()
        a = Access(self.company.key, "ad", g, g, True, True, True, True, True, False, today)
        self.assertEqual(access_gate(self.company, a, today), "continue_existing_auth_context")
        for changes in (dict(user_authenticated=False), dict(approved=False), dict(ready=False),
                        dict(provider="local"), dict(active=False), dict(directory_enabled=False),
                        dict(mapped_guid=uuid4()), dict(ends=today-timedelta(days=1))):
            self.assertEqual(access_gate(self.company, replace(a, **changes), today), "deny")
        self.assertEqual(access_gate(self.company, replace(a, first_change=True), today), "change_only")
        self.assertEqual(access_gate(self.company, a, today-timedelta(days=1)), "deny")

    def test_bad_bundle_and_cross_role_secret(self):
        path = self.path.parent
        (path/"ad_auth").write_text("marker")
        (path/"ad_prov").write_text("other")
        with self.assertRaises(ValueError):
            check_role_mount("auth", path)
        with self.assertRaises(ValueError):
            context(path/"ad_auth", "0"*64)

    def test_starttls(self):
        class Response(BytesIO):
            def sendall(self, value):
                self.request = value
            def recv(self, n):
                return self.read(n)
        success = bytes.fromhex("300c02010178070a010004000400")
        _upgrade(Response(success))
        for invalid in (success[:-1], success.replace(b"\x0a\x01\x00", b"\x0a\x01\x35"),
                        b"\x30\x84\x01\x00\x00\x00", b"\0", b""):
            with self.assertRaises((ValueError, EOFError)):
                _upgrade(Response(invalid))


if __name__ == "__main__":
    unittest.main()
