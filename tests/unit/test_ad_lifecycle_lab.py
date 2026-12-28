"""No live directory, secrets, app imports or production DB. All people are generated."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date
from pathlib import Path
import tempfile
import unittest
from uuid import uuid4

from ad_worker.journal import Stale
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
        self.hr = Roster(self.file, self.co, self.top, clock=lambda: self.now,
                         today=lambda: date(2026, 12, 24))
        self.worker = LabWorker(self.hr, self.directory)

    def join(self, user, login, number, manager):
        return Event(self.co.key, user, uuid4(), 1, "join", login, number, "ENG",
                     uuid4(), uuid4(), True, 1, "Test", "Sample", "P1", "employee", manager,
                     date(2026, 12, 1))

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

    def test_kst_hire_and_future_rehire_do_not_enable_early(self):
        with self.assertRaises(ValueError):
            self.hr.approve(replace(self.event, hire_date=None))
        tomorrow = date(2026, 12, 25)
        future = replace(self.event, hire_date=tomorrow)
        self.assertEqual(self.hr.approve(future), "accepted")
        self.assertEqual(self.worker.process(future), "waiting_hire_date")
        self.assertFalse(self.hr.session_current(future.user, future.version))
        self.assertEqual(len(self.directory.entries), 1)
        self.hr.today = lambda: tomorrow
        self.assertEqual(self.worker.process(future), "succeeded")
        moved_date = self.next_event(future, "change", hire_date=date(2026, 12, 23))
        self.assertEqual(self.hr.approve(moved_date), "rejected")
        retired = self.next_event(future, "retire")
        item = self.run_event(retired)
        back = self.next_event(retired, "rehire", hire_date=date(2026, 12, 30), verified_guid=item.guid)
        self.assertEqual(self.hr.approve(back), "accepted")
        self.assertEqual(self.worker.process(back), "waiting_hire_date")
        self.assertFalse(self.directory.read(item.guid).enabled)
        self.hr.today = lambda: date(2026, 12, 30)
        self.assertEqual(self.worker.process(back), "succeeded")
        self.assertTrue(self.directory.read(item.guid).enabled)

    def test_future_manager_cannot_take_earlier_report(self):
        manager = replace(self.event, hire_date=date(2027, 1, 10))
        self.hr.approve(manager)
        other = self.join(uuid4(), "earlier", "E09", manager.user)
        self.assertEqual(self.hr.approve(other), "rejected")

    def test_parallel_same_person_same_version(self):
        self.run_event(self.event)
        changes = [self.next_event(self.event, "change", department=code) for code in ("HR", "FIN")]
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(self.hr.approve, changes))
        self.assertCountEqual(results, ["accepted", "rejected"])
        self.assertFalse(self.hr.session_current(self.event.user, 1))
        winner = changes[results.index("accepted")]
        self.assertEqual(self.worker.process(changes[results.index("rejected")]), "not_current")
        self.assertEqual(self.worker.process(winner), "succeeded")
        self.assertEqual(self.worker.inspect(winner), set())

    def test_concurrent_workers_do_not_duplicate_same_decision(self):
        self.hr.approve(self.event)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(self.worker.process, [self.event, self.event]))
        self.assertIn("succeeded", results)
        self.assertLessEqual(set(results), {"busy", "succeeded"})
        self.assertEqual(self.audit(self.event).count("start_create_disabled"), 1)
        self.assertEqual(len(self.directory.entries), 2)

    def test_partial_grant_refusal_requires_explicit_recovery(self):
        e = replace(self.event, extras=("HR", "OPS"))
        groups = sorted(e.target(self.co)[1])
        self.directory.reject_step = "add_" + groups[1].hex
        self.hr.approve(e)
        self.assertEqual(self.worker.process(e), "manual_review")
        img = next(i for i in self.directory.entries.values() if i.user == e.user)
        self.assertEqual(img.groups, {groups[0]})
        self.assertFalse(img.enabled or self.hr.session_current(e.user, e.version))
        with self.assertRaises(Review):
            self.worker.confirm_refusal(e)
        self.directory.reject_step = None
        self.worker.confirm_refusal(e)
        self.assertEqual(self.worker.process(e), "succeeded")
        self.assertEqual(self.audit(e).count("start_add_" + groups[0].hex), 1)
        self.assertEqual(self.worker.inspect(e), set())

    def test_retirement_revoke_failure_keeps_both_gates_closed(self):
        first = self.run_event(self.event)
        old = self.event
        retire = self.next_event(old, "retire")
        self.hr.approve(retire)
        self.directory.reject_step = "remove_" + sorted(first.groups)[-1].hex
        self.assertEqual(self.worker.process(retire), "manual_review")
        self.assertFalse(self.hr.session_current(old.user, old.version))
        item = self.directory.read(first.guid)
        self.assertFalse(item.enabled)
        self.assertEqual(len(item.groups), 1)
        self.assertNotEqual(item.ou, self.co.retired)
        self.directory.reject_step = None
        self.directory.entries[item.guid] = replace(item, enabled=True)
        with self.assertRaises(Review):
            self.worker.confirm_refusal(retire)
        self.directory.entries[item.guid] = item
        self.worker.confirm_refusal(retire)
        self.assertEqual(self.worker.process(retire), "succeeded")
        final = self.directory.read(first.guid)
        self.assertEqual(final.ou, self.co.retired)
        self.assertFalse(final.enabled or final.groups)

    def test_move_timeout_cannot_be_treated_as_refusal(self):
        self.run_event(self.event)
        event = self.next_event(self.event, "change", department="HR")
        self.hr.approve(event)
        self.directory.lose_reply = "admin_move"
        self.assertEqual(self.worker.process(event), "manual_review")
        with self.assertRaises(Review):
            self.worker.confirm_refusal(event)
        self.directory.offline = True
        with self.assertRaises(ConnectionError):
            self.worker.confirm_receipt(event)
        self.assertFalse(self.hr.session_current(event.user, event.version))
        self.directory.offline = False
        self.worker.confirm_receipt(event)
        self.assertEqual(self.worker.process(event), "succeeded")
        self.assertEqual(self.audit(event).count("start_admin_move"), 1)

    def fail_audit(self, kind):
        with self.hr.tx() as db:
            db.execute("CREATE TABLE inject(event TEXT)")
            db.execute("INSERT INTO inject VALUES(?)", (kind,))
            db.execute("""CREATE TRIGGER inject_failure BEFORE INSERT ON audit
                WHEN NEW.event IN (SELECT event FROM inject)
                BEGIN SELECT RAISE(ABORT,'test audit unavailable'); END""")

    def clear_failure(self):
        with self.hr.tx() as db:
            db.execute("DELETE FROM inject")

    def test_revocation_audit_failure_survives_restart(self):
        self.run_event(self.event)
        retire = self.next_event(self.event, "retire")
        self.fail_audit("previous_sessions_invalidated")
        self.assertEqual(self.hr.approve(retire), "audit_unavailable")
        self.restart()
        self.assertFalse(self.hr.session_current(self.event.user, 1))
        self.assertEqual(self.worker.process(retire), "not_current")
        self.assertEqual(self.hr.approve(self.next_event(self.event, "change")), "access_hold")
        self.clear_failure()
        self.assertEqual(self.hr.approve(retire), "accepted")
        self.assertEqual(self.audit(retire).count("approved_retire"), 1)
        self.assertIn("audit_restored", self.audit(retire))
        self.assertEqual(self.worker.process(retire), "succeeded")

    def test_intent_audit_failure_before_write(self):
        self.hr.approve(self.event)
        self.fail_audit("start_create_disabled")
        self.assertEqual(self.worker.process(self.event), "audit_unavailable")
        self.assertEqual(len(self.directory.entries), 1)
        self.assertFalse(self.hr.session_current(self.event.user, 1))
        self.clear_failure()
        self.now += 91
        self.assertEqual(self.worker.process(self.event), "succeeded")

    def test_audit_loss_after_write_does_not_recreate(self):
        self.hr.approve(self.event)
        self.fail_audit("done_create_disabled")
        self.assertEqual(self.worker.process(self.event), "audit_unavailable")
        self.assertEqual(len(self.directory.entries), 2)
        self.clear_failure()
        self.now += 91
        self.restart()
        self.assertEqual(self.worker.process(self.event), "manual_review")
        self.worker.confirm_receipt(self.event)
        self.assertEqual(self.worker.process(self.event), "succeeded")
        self.assertEqual(self.audit(self.event).count("start_create_disabled"), 1)

    def test_process_restart_after_durable_retry(self):
        import os
        import subprocess
        import sys
        source = """
import sys
from uuid import UUID
from datetime import date
from ad_worker.lab_policy import Event, installation
from ad_worker.lab_worker import LabWorker, Fixture
from ad_worker.lab_roster import Roster
company, top, user, req, proposer, approver = map(UUID,sys.argv[2:])
hr=Roster(sys.argv[1], installation(company), top, clock=lambda:0, today=lambda:date(2026,12,24))
e=Event(company,user,req,1,'join','fixture-one','E1','ENG',proposer,approver,True,1,
        'Test','Sample','P1','employee',top,date(2026,12,1))
port=Fixture()
port.offline=True
if hr.approve(e)!='accepted' or LabWorker(hr,port).process(e)!='retry_wait':
    raise RuntimeError('checkpoint failure')
"""
        e = self.event
        subprocess.run([sys.executable, "-B", "-c", source, str(self.file),
                        *map(str, (self.co.key, self.top, e.user, e.request, e.proposer, e.approver))],
                       env=dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[2] / "apps")),
                       timeout=30, check=True)
        self.restart()
        self.assertEqual(self.worker.run_job(e.key), "retry_wait")
        self.now = 40
        self.assertEqual(self.worker.run_job(e.key), "succeeded")
        self.assertEqual(self.audit(e).count("start_create_disabled"), 1)

    def test_malformed_or_modified_approval_refused_before_write(self):
        from ad_worker.queue_store import Queue
        with self.assertRaises(ValueError):
            Queue(self.co, self.hr).enqueue(self.event)
        event = replace(self.event, extras=("OPS", "HR"))
        self.hr.approve(event)
        self.restart()
        self.assertEqual(self.hr.load_event(event.key), event)
        with self.hr.tx() as db:
            db.execute("UPDATE lab_payload SET body=replace(body,'OPS','FIN') WHERE job=?", (event.key,))
        self.assertEqual(self.worker.run_job(event.key), "invalid_approval")
        self.assertEqual(self.worker.run_job("unknown"), "invalid_approval")
        self.assertEqual(len(self.directory.entries), 1)

    def test_rehire_round_trip_by_job_key(self):
        item = self.run_event(self.event)
        retired = self.next_event(self.event, "retire")
        self.run_event(retired)
        back = self.next_event(retired, "rehire", verified_guid=item.guid,
                               hire_date=date(2026, 12, 24), extras=("OPS",))
        self.hr.approve(back)
        self.restart()
        self.assertEqual(self.worker.run_job(retired.key), "not_current")
        self.assertEqual(self.worker.run_job(back.key), "succeeded")
        self.assertTrue(self.directory.read(item.guid).enabled)
        self.assertEqual(self.worker.inspect(back), set())

    def test_lock_observation_revokes_past_sessions_even_after_unlock(self):
        event = self.event
        item = self.run_event(event)
        self.directory.entries[item.guid] = replace(item, must_change=False)
        day = date(2026, 12, 24)
        state = Access(self.co.key, "ad", item.guid, item.guid, True, True, True, True, True, False, day)
        first = evaluate(self.worker, event, state, "authenticated", day)
        self.assertEqual((first.status, first.security_epoch), (200, 0))
        self.hr.observe_lock(event.user, item.guid, locked=True, sequence=2)
        self.restart()
        self.assertEqual(evaluate(self.worker, event, state, "authenticated", day).status, 401)
        self.assertFalse(self.hr.session_current(event.user, 1))
        self.assertEqual(self.hr.observe_lock(event.user, item.guid, locked=False, sequence=1), "ignored")
        self.assertEqual(self.hr.observe_lock(event.user, item.guid, locked=True, sequence=2), "ignored")
        self.assertEqual(self.audit(event).count("lock_observed"), 1)
        with self.assertRaises(ValueError):
            self.hr.observe_lock(event.user, item.guid, locked=False, sequence=2)
        self.hr.observe_lock(event.user, item.guid, locked=False, sequence=3)
        self.assertFalse(self.hr.session_current(event.user, 1, security_epoch=first.security_epoch))
        fresh = evaluate(self.worker, event, state, "authenticated", day)
        self.assertEqual((fresh.status, fresh.security_epoch), (200, 1))
        self.assertTrue(self.hr.session_current(event.user, 1, security_epoch=fresh.security_epoch))
        self.assertEqual(self.directory.read(item.guid).enabled, True)
        self.assertTrue(self.hr.current(event))

    def test_unverified_lock_cannot_modify_different_account(self):
        item = self.run_event(self.event)
        for bad in (uuid4(), next(x.guid for x in self.directory.entries.values() if x.user == self.top)):
            with self.assertRaises(ValueError):
                self.hr.observe_lock(item.user, bad, locked=True, sequence=1)
        self.assertTrue(self.hr.session_current(item.user, 1))

    def test_lock_blocks_promotion_but_not_termination(self):
        item = self.run_event(self.event)
        self.hr.observe_lock(item.user, item.guid, locked=True, sequence=1)
        promotion = self.next_event(self.event, "change", position="P3", role="dept_manager")
        self.hr.approve(promotion)
        self.assertEqual(self.worker.run_job(promotion.key), "waiting_unlock")
        self.assertEqual(self.directory.read(item.guid), item)
        retired = self.next_event(promotion, "retire")
        end = self.run_event(retired)
        self.assertFalse(end.enabled or end.groups)
        self.assertEqual(end.ou, self.co.retired)
        self.assertEqual(self.worker.run_job(promotion.key), "not_current")
        self.hr.observe_lock(item.user, item.guid, locked=False, sequence=2)
        self.assertFalse(self.hr.session_current(item.user, retired.version, security_epoch=1))

    def test_lock_audit_error_cannot_reopen_access(self):
        from ad_worker.lab_roster import AuditUnavailable
        item = self.run_event(self.event)
        self.fail_audit("lock_observed")
        self.assertEqual(self.hr.observe_lock(item.user, item.guid, locked=True, sequence=1),
                         "blocked_audit_unavailable")
        self.restart()
        self.assertFalse(self.hr.session_current(item.user, 1))
        with self.hr.tx() as db:
            db.execute("UPDATE inject SET event='unlock_observed'")
        with self.assertRaises(AuditUnavailable):
            self.hr.observe_lock(item.user, item.guid, locked=False, sequence=2)
        self.assertFalse(self.hr.session_current(item.user, 1, security_epoch=1))

    def test_grade_alone_does_not_elevate_and_role_only_recovers(self):
        first = self.run_event(self.event)
        grade = self.next_event(self.event, "change", position="P3")
        changed = self.run_event(grade)
        self.assertEqual(first.groups, changed.groups)
        self.assertEqual(changed.attributes[2], "P3")
        role = self.next_event(grade, "change", role="dept_manager")
        self.hr.approve(role)
        self.directory.lose_reply = "add_" + role_group(self.co, "dept_manager").hex
        self.assertEqual(self.worker.run_job(role.key), "manual_review")
        self.assertFalse(self.directory.read(first.guid).enabled)
        self.restart()
        self.worker.confirm_receipt(role)
        self.assertEqual(self.worker.run_job(role.key), "succeeded")
        self.assertEqual(self.worker.run_job(role.key), "succeeded")
        final = self.directory.read(first.guid)
        self.assertEqual(final.ou, first.ou)
        self.assertEqual(final.groups, {self.co.route("ENG")[1], role_group(self.co, "dept_manager")})
        self.assertNotIn("done_admin_move", self.audit(role))

    def interrupted_rehire(self, confirm=True):
        guid = self.run_event(self.event).guid
        retired = self.next_event(self.event, "retire")
        self.run_event(retired)
        back = self.next_event(retired, "rehire", verified_guid=guid, extras=("HR",))
        self.assertEqual(self.hr.approve(back), "accepted")
        self.directory.lose_reply = "enable"
        self.assertEqual(self.worker.process(back), "manual_review")
        self.assertTrue(self.directory.read(guid).enabled)
        if confirm:
            self.worker.confirm_receipt(back)
            self.assertEqual(self.work_state(back), ("retry_wait", None, 1))
        return back, self.next_event(back, "retire")

    def work_state(self, event):
        with self.hr.tx() as db:
            return tuple(db.execute("""SELECT status,pending,reserved FROM work
                JOIN identity_map USING(owner) WHERE job=?""", (event.key,)).fetchone())

    def test_confirmed_rehire_yields_to_retirement(self):
        back, out = self.interrupted_rehire()
        guid = back.verified_guid
        foreign = uuid4()
        img = self.directory.read(guid)
        self.directory.entries[guid] = replace(img, groups=img.groups | {foreign})
        self.assertEqual(self.hr.approve(out), "accepted")
        self.assertFalse(self.hr.session_current(back.user, back.version))
        self.restart()
        self.assertEqual(self.worker.run_job(out.key), "succeeded")
        final = self.directory.read(guid)
        self.assertEqual((final.enabled, final.groups, final.ou), (False, {foreign}, self.co.retired))
        self.assertEqual(self.work_state(out), ("succeeded", None, 1))
        self.assertEqual(self.work_state(back)[0], "superseded")
        self.assertEqual(self.hr.approve(out), "duplicate")
        self.assertEqual(self.hr.approve(back), "duplicate")
        self.assertEqual(self.worker.run_job(back.key), "not_current")
        self.assertEqual(self.worker.run_job(out.key), "succeeded")
        self.assertEqual(self.audit(back).count("done_enable"), 1)
        self.assertEqual(self.audit(out).count("done_disable"), 1)
        self.assertEqual(self.audit(out).count("previous_sessions_invalidated"), 1)
        self.assertEqual(self.directory.read(guid), final)

    def test_rehire_lease_cannot_delay_or_reverse_retirement(self):
        back, out = self.interrupted_rehire()
        status, token = self.hr.claim(back)
        self.assertEqual(status, "leased")
        with ThreadPoolExecutor(max_workers=2) as workers:
            self.assertCountEqual(workers.map(self.hr.approve, [out, out]), ["accepted", "duplicate"])
        self.assertEqual(self.work_state(back), ("superseded", None, 0))
        with self.assertRaises(Stale):
            self.hr.finish(back.key, token, "succeeded", reserve=False)
        with ThreadPoolExecutor(max_workers=3) as workers:
            results = list(workers.map(self.worker.process, [out, back, out]))
        self.assertIn("succeeded", results)
        self.assertEqual(results[1], "not_current")
        self.assertTrue(set(results) <= {"busy", "succeeded", "not_current"})
        self.assertEqual(self.audit(out).count("prior_rehire_reservation_released"), 1)
        self.assertEqual(self.audit(out).count("done_disable"), 1)
        self.assertEqual(self.audit(back).count("superseded_after_enable"), 1)
        self.assertEqual(self.worker.inspect(out), set())
        self.assertFalse(self.directory.read(back.verified_guid).enabled)

    def test_unconfirmed_enable_requires_review_even_for_retirement(self):
        back, out = self.interrupted_rehire(confirm=False)
        self.assertEqual(self.hr.approve(out), "accepted")
        self.assertEqual(self.worker.process(out), "manual_review")
        self.assertFalse(self.hr.session_current(back.user, back.version))
        self.assertEqual(self.work_state(back), ("manual_review", "enable", 1))
        self.assertNotIn("prior_rehire_reservation_released", self.audit(out))

    def test_rehire_proof_mismatch_does_not_release_reservation(self):
        back, out = self.interrupted_rehire()
        with self.hr.tx() as db:
            db.execute("UPDATE identity_map SET guid=? WHERE guid=?", (str(uuid4()), str(back.verified_guid)))
        self.assertEqual(self.hr.approve(out), "accepted")
        self.assertEqual(self.worker.process(out), "manual_review")
        self.assertEqual(self.work_state(back), ("retry_wait", None, 1))
        self.assertFalse(self.hr.session_current(back.user, back.version))
        self.assertNotIn("start_disable", self.audit(out))

    def test_retirement_after_enable_survives_audit_outage_and_directory_restart(self):
        back, out = self.interrupted_rehire()
        self.fail_audit("prior_rehire_reservation_released")
        self.assertEqual(self.hr.approve(out), "audit_unavailable")
        self.restart()
        self.assertFalse(self.hr.session_current(back.user, back.version))
        self.assertEqual(self.worker.process(back), "not_current")
        self.assertEqual(self.work_state(back), ("retry_wait", None, 1))
        self.assertNotIn("superseded_after_enable", self.audit(back))
        self.clear_failure()
        self.assertEqual(self.hr.approve(out), "accepted")
        self.directory.offline = True
        self.assertEqual(self.worker.process(out), "retry_wait")
        self.restart()
        self.directory.offline = False
        self.now += 45
        self.assertEqual(self.worker.run_job(out.key), "succeeded")
        self.assertEqual(self.audit(out).count("prior_rehire_reservation_released"), 1)
        self.assertEqual(self.audit(out).count("audit_restored"), 1)
        self.assertEqual(self.worker.inspect(out), set())
        self.assertEqual(self.worker.process(back), "not_current")
