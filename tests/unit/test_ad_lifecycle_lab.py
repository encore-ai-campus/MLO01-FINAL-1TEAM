"""No live directory, secrets, app imports or production DB. All people are generated."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date
from pathlib import Path
import tempfile
import unittest
from uuid import uuid4

from ad_worker.lab_access import evaluate
from ad_worker.lab_policy import Event, installation, role_group
from ad_worker.lab_roster import Roster
from ad_worker.lab_worker import Fixture, LabWorker
from ad_worker.policy import Access, DEPARTMENTS
from ad_worker.worker import Review


class LabTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.file = Path(tmp.name) / "lab.db"
        self.co = installation(uuid4())
        self.top = uuid4()
        self.directory = Fixture()
        self.now = 0
        self.restart()
        self.head = self.join(self.top, "leader", "E0", None)
        self.run_event(self.head)
        self.event = self.join(uuid4(), "fixture-one", "E1", self.top)

    def restart(self):
        self.hr = Roster(self.file, self.co, self.top, clock=lambda: self.now)
        self.worker = LabWorker(self.hr, self.directory)

    def join(self, user, login, number, manager):
        return Event(self.co.key, user, uuid4(), 1, "join", login, number, "ENG",
                     uuid4(), uuid4(), True, 1, "Test", "Sample", "P1", "employee", manager)

    def next_event(self, prev, action, **changes):
        return replace(prev, version=prev.version + 1, request=uuid4(), action=action,
                       **{"verified_guid": None, **changes})

    def run_event(self, event):
        self.assertEqual(self.hr.approve(event), "accepted")
        self.assertEqual(self.worker.process(event), "succeeded")
        self.assertEqual(self.worker.inspect(event), set())
        return next(i for i in self.directory.entries.values() if i.user == event.user)

    def audit(self, e):
        with self.hr.tx() as db:
            return [r[0] for r in db.execute("SELECT event FROM audit WHERE job=? ORDER BY sequence", (e.key,))]

    def test_all_primary_routes_and_upn(self):
        for index, dept in enumerate(DEPARTMENTS):
            e = replace(self.join(uuid4(), "x" * 19 + str(index), "S" + str(index), self.top),
                        department=dept)
            item = self.run_event(e)
            ou, group = self.co.route(dept)
            self.assertEqual(item.ou, ou)
            self.assertEqual(item.upn, e.login + "@fixture.invalid")
            self.assertEqual(item.groups, {group, role_group(self.co, "employee")})
            self.assertTrue(item.must_change)
            steps = self.audit(e)
            self.assertLess(steps.index("done_create_disabled"), steps.index("start_enable"))
            self.assertLess(steps.index("done_require_change"), steps.index("start_enable"))

    def test_invalid_department_role_and_identity_never_write(self):
        for bad in ({"department": "COMMON"}, {"extras": ("HR", "HR")}, {"extras": ("ENG",)},
                    {"extras": ("BAD",)}, {"login": "x" * 21}, {"login": "ceo@example"},
                    {"first_name": ""}, {"last_name": "123"}, {"first_name": "가"},
                    {"role": "admin"}, {"position": ""}, {"manager": self.event.user},
                    {"approver": self.event.proposer}, {"company": uuid4()}, {"approved": False}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.hr.approve(replace(self.event, **bad))
        self.assertEqual(len(self.directory.entries), 1)

    def test_inventory_mismatch_and_real_adapter_rejected(self):
        a, b, *rest = self.co.routes
        wrong = replace(self.co, routes=((a[0], b[1], a[2]), (b[0], a[1], b[2]), *rest))
        for co in (wrong, replace(self.co, mode="local"), replace(self.co, suffix="different.invalid")):
            with self.assertRaises(ValueError):
                self.event.validate(co)
        with self.assertRaises(TypeError):
            LabWorker(self.hr, object())

    def test_manager_exception_unknown_and_cycle(self):
        for manager in (None, uuid4()):
            self.assertEqual(self.hr.approve(replace(self.event, manager=manager)), "rejected")
        self.run_event(self.event)
        child = self.join(uuid4(), "fixture-two", "E2", self.event.user)
        self.run_event(child)
        self.assertEqual(self.hr.approve(self.next_event(self.event, "change", manager=child.user)), "rejected")
        self.assertEqual(self.hr.approve(self.next_event(self.head, "change", manager=child.user)), "rejected")

    def test_add_remove_extra_role_position_and_transfer(self):
        first = self.run_event(self.event)
        foreign = uuid4()
        self.directory.entries[first.guid] = replace(first, groups=first.groups | {foreign})
        extra = self.next_event(self.event, "change", extras=("HR", "OPS"), role="dept_manager", position="P2")
        second = self.run_event(extra)
        self.assertEqual(second.groups, {foreign, role_group(self.co, "dept_manager"),
                                         *(self.co.route(c)[1] for c in ("ENG", "HR", "OPS"))})
        self.assertEqual(second.attributes[2], "P2")
        move = self.next_event(extra, "change", department="HR", extras=(), role="employee")
        third = self.run_event(move)
        self.assertEqual(third.guid, first.guid)
        self.assertEqual(third.ou, self.co.route("HR")[0])
        self.assertEqual(third.groups, {foreign, self.co.route("HR")[1], role_group(self.co, "employee")})
        steps = self.audit(move)
        self.assertLess(steps.index("done_disable"), steps.index("start_admin_move"))
        self.assertLess(steps.index("done_admin_move"), steps.index("start_enable"))

    def test_leave_resume_disable_revoke_before_network_recovers(self):
        e = self.event
        self.run_event(e)
        leave = self.next_event(e, "leave")
        self.assertTrue(self.hr.session_current(e.user, 1))
        self.assertEqual(self.hr.approve(leave), "accepted")
        self.directory.offline = True
        self.assertFalse(self.hr.session_current(e.user, 1))
        self.assertEqual(self.worker.process(leave), "retry_wait")
        self.directory.offline = False
        self.now += 45
        self.restart()
        self.assertEqual(self.worker.process(leave), "succeeded")
        self.assertFalse(self.hr.session_current(e.user, 2))
        back = self.next_event(leave, "resume")
        self.assertTrue(self.run_event(back).enabled)
        disabled = self.run_event(self.next_event(back, "disable"))
        self.assertFalse(disabled.enabled)
        self.assertFalse(disabled.groups)

    def test_retire_rehire_reservation_and_person_proof(self):
        first = self.run_event(self.event)
        self.directory.entries[first.guid] = replace(first, must_change=False)
        retired = self.next_event(self.event, "retire")
        last = self.run_event(retired)
        self.assertEqual(last.ou, self.co.retired)
        self.assertFalse(last.enabled or last.groups)
        self.restart()
        for login, employee in ((self.event.login, "E99"), ("other", "e1")):
            self.assertEqual(self.hr.approve(self.join(uuid4(), login, employee, self.top)), "rejected")
        with self.assertRaises(ValueError):
            self.hr.approve(self.next_event(retired, "rehire"))
        self.assertEqual(self.hr.approve(self.next_event(retired, "rehire", verified_guid=uuid4())), "rejected")
        self.assertEqual(self.hr.approve(self.next_event(retired, "resume")), "rejected")
        back = self.run_event(self.next_event(retired, "rehire", verified_guid=first.guid, department="CX"))
        self.assertEqual(back.guid, first.guid)
        self.assertTrue(back.enabled and back.must_change)
        self.assertEqual(len(self.directory.entries), 2)

    def test_existing_directory_collision_never_auto_link(self):
        head = next(iter(self.directory.entries.values()))
        self.directory.entries[head.guid] = replace(head, login=self.event.login.upper())
        self.assertEqual(self.hr.approve(self.event), "accepted")
        self.assertEqual(self.worker.process(self.event), "manual_review")
        self.assertEqual(self.worker.inspect(self.event), {"unlinked"})
        with self.assertRaises(Review):
            self.worker.confirm_receipt(self.event)
        self.assertEqual(len(self.directory.entries), 1)

    def test_replay_and_approval_content_conflict(self):
        self.run_event(self.event)
        count = len(self.directory.receipts)
        self.restart()
        self.assertEqual(self.hr.approve(self.event), "duplicate")
        self.assertEqual(self.worker.process(self.event), "succeeded")
        forged = replace(self.event, role="dept_manager")
        self.assertEqual(self.hr.approve(forged), "rejected")
        self.assertEqual(self.worker.process(forged), "not_current")
        self.assertEqual(len(self.directory.receipts), count)
        self.run_event(self.next_event(self.event, "retire"))
        self.assertEqual(self.worker.process(self.event), "not_current")

    def test_concurrent_hires_with_same_id_only_one_reservation(self):
        second = replace(self.event, user=uuid4(), employee="E2", request=uuid4())
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(self.hr.approve, [self.event, second]))
        self.assertCountEqual(outcomes, ["accepted", "rejected"])

    def test_retry_budget_and_no_directory_writes(self):
        self.hr.approve(self.event)
        self.directory.offline = True
        for delay in (40, 130, 610):
            self.assertEqual(self.worker.process(self.event), "retry_wait")
            self.assertEqual(self.worker.process(self.event), "retry_wait")
            self.now += delay
        self.assertEqual(self.worker.process(self.event), "manual_review")
        self.assertEqual(len(self.directory.entries), 1)
        self.assertEqual(self.audit(self.event).count("retry_wait"), 3)

    def test_uncertain_create_reopen_confirm_same_guid_once(self):
        self.hr.approve(self.event)
        self.directory.lose_reply = "create_disabled"
        self.assertEqual(self.worker.process(self.event), "manual_review")
        entry = next(i for i in self.directory.entries.values() if i.user == self.event.user)
        self.assertFalse(entry.enabled)
        self.restart()
        self.worker.confirm_receipt(self.event)
        self.assertEqual(self.worker.process(self.event), "succeeded")
        self.assertTrue(self.directory.entries[entry.guid].enabled)
        self.assertEqual(len(self.directory.entries), 2)
        self.assertEqual(self.audit(self.event).count("start_create_disabled"), 1)
        with self.assertRaises(Review):
            self.worker.confirm_receipt(self.event)

    def test_lost_group_and_move_reply_then_recover(self):
        self.hr.approve(self.event)
        self.directory.lose_reply = "add_" + self.co.route("ENG")[1].hex
        self.assertEqual(self.worker.process(self.event), "manual_review")
        self.worker.confirm_receipt(self.event)
        self.assertEqual(self.worker.process(self.event), "succeeded")
        move = self.next_event(self.event, "change", department="HR")
        self.hr.approve(move)
        self.directory.lose_reply = "admin_move"
        self.assertEqual(self.worker.process(move), "manual_review")
        self.assertFalse(self.hr.session_current(move.user, move.version))
        self.restart()
        self.worker.confirm_receipt(move)
        self.assertEqual(self.worker.process(move), "succeeded")
        self.assertEqual(self.audit(move).count("start_admin_move"), 1)

    def test_mismatched_receipt_denied(self):
        self.hr.approve(self.event)
        self.directory.lose_reply = "require_change"
        self.assertEqual(self.worker.process(self.event), "manual_review")
        _, item = self.directory.receipts[self.event.key, "require_change"]
        self.directory.entries[item.guid] = replace(item, must_change=False)
        with self.assertRaises(Review):
            self.worker.confirm_receipt(self.event)
        self.assertFalse(self.directory.entries[item.guid].enabled)

    def test_drift_detected_without_reverse_sync_or_reactivation(self):
        item = self.run_event(self.event)
        self.directory.entries[item.guid] = replace(item, enabled=False, groups=frozenset(),
                                                     ou=self.co.retired, attributes=())
        self.assertEqual(self.worker.inspect(self.event), {"enabled", "ou", "managed_groups", "attributes"})
        self.assertTrue(self.hr.current(self.event))
        change = self.next_event(self.event, "change", department="FIN")
        self.hr.approve(change)
        self.assertEqual(self.worker.process(change), "manual_review")
        self.assertFalse(self.directory.entries[item.guid].enabled)
        for bad in ({"managed_ordinary_user": False}, {"ou": uuid4()}, {"upn": "unknown"}):
            self.directory.entries[item.guid] = replace(item, **bad)
            self.assertEqual(self.worker.inspect(change), {"identity_or_scope"})

    def test_approval_and_authentication_are_independent(self):
        item = self.run_event(self.event)
        today = date(2026, 12, 24)
        state = Access(self.co.key, "ad", item.guid, item.guid, True, True, True, True, True, False, today)

        def outcome(result="authenticated", **changes):
            return evaluate(self.worker, self.event, replace(state, **changes), result, today)

        self.assertEqual(outcome().gate, "change_only")
        self.directory.entries[item.guid] = replace(item, must_change=False)
        self.assertEqual(outcome().gate, "continue_existing_auth_context")
        for reason in ("network", "tls", "crl", "dns", "vpn", "timeout"):
            self.assertEqual(outcome(reason).status, 503)
        for reason in ("locked", "expired", "bad_password", "unknown"):
            self.assertEqual(outcome(reason).status, 401)
        for changes in ({"approved": False}, {"ready": False}, {"active": False}, {"provider": "local"},
                        {"mapped_guid": uuid4()}, {"authenticated_guid": uuid4()}):
            self.assertEqual(outcome(**changes).status, 403)
        self.hr.approve(self.next_event(self.event, "retire"))
        self.assertEqual(outcome().status, 403)

    def test_retirement_supersedes_earlier_retry(self):
        entry = self.run_event(self.event)
        move = self.next_event(self.event, "change", department="SLS")
        self.assertEqual(self.hr.approve(move), "accepted")
        self.directory.offline = True
        self.assertEqual(self.worker.process(move), "retry_wait")
        retire = self.next_event(move, "retire")
        self.assertEqual(self.hr.approve(retire), "accepted")
        self.assertFalse(self.hr.session_current(self.event.user, 1))
        self.assertEqual(self.worker.process(retire), "retry_wait")
        self.directory.offline = False
        self.now += 45
        self.restart()
        self.assertEqual(self.worker.process(move), "not_current")
        self.assertEqual(self.worker.process(retire), "succeeded")
        final = self.directory.read(entry.guid)
        self.assertFalse(final.enabled or final.groups)
        self.assertEqual(final.ou, self.co.retired)
        self.assertFalse(self.hr.session_current(retire.user, retire.version))

    def test_uncertain_enable_is_not_replayed(self):
        self.hr.approve(self.event)
        self.directory.lose_reply = "enable"
        self.assertEqual(self.worker.process(self.event), "manual_review")
        self.assertFalse(self.hr.session_current(self.event.user, 1))
        self.restart()
        self.worker.confirm_receipt(self.event)
        self.assertEqual(self.worker.process(self.event), "succeeded")
        self.assertEqual(self.audit(self.event).count("start_enable"), 1)

    def test_no_personal_attributes_in_audit(self):
        self.run_event(self.event)
        with self.hr.tx() as db:
            audit = str([tuple(row) for row in db.execute("SELECT * FROM audit")])
            actors = db.execute("SELECT proposer,approver FROM lab_approvals WHERE job=?",
                                (self.event.key,)).fetchone()
            self.assertEqual(tuple(actors), (str(self.event.proposer), str(self.event.approver)))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM lab_approvals").fetchone()[0], 2)
        for value in (self.event.login, self.event.first_name, self.event.last_name, "password", "fixture.invalid"):
            self.assertNotIn(value, audit)
