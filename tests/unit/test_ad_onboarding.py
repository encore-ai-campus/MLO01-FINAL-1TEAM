"""Ordinary registration and AD effects in disposable synthetic stores only."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from datetime import date, timedelta
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from ad_worker.lab_access import evaluate
from ad_worker.lab_dispatch import LabDispatch
from ad_worker.lab_hire import RegisteredHire
from ad_worker.lab_policy import Event, installation, role_group
from ad_worker.lab_roster import AuditUnavailable, Roster
from ad_worker.lab_worker import Fixture, LabWorker
from ad_worker.login_id import candidates
from ad_worker.onboarding import DepartmentScope, accept_hire, run_hire
from ad_worker.policy import Access


class RegistrationTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "test.db"
        self.today = date(2030, 1, 2)
        self.now = 0
        self.company = installation(uuid4())
        self.top = uuid4()
        self.directory = Fixture()
        self.restart()
        self.head = Event(self.company.key, self.top, uuid4(), 1, "join", "head", "E0", "FIN",
                          uuid4(), uuid4(), True, 1, "One", "Sample", "P3", "dept_manager",
                          None, self.today)
        self.assertEqual(self.roster.approve(self.head), "accepted")
        self.assertEqual(self.worker.run_job(self.head.key), "succeeded")
        self.guid = next(iter(self.directory.entries))
        self.hire = RegisteredHire(self.company.key, uuid4(), 1, uuid4(), self.top, "E1",
                                   next(candidates("Sample", "Two-X")), "Two-X", "Sample",
                                   "Fixture Two", "FIN", "P1", "Analyst", "new_hire",
                                   self.top, self.guid, "v1", self.today, uuid4())
        self.scope = DepartmentScope(self.company.key, "FIN", self.top, self.top, "v1")
        self.notice = {"request_id": str(self.hire.request), "revision": 1}

    def restart(self):
        self.roster = Roster(self.path, self.company, self.top,
                             clock=lambda: self.now, today=lambda: self.today)
        self.worker = LabWorker(self.roster, self.directory)

    def accept(self, hire=None, scope=None, mode="ad", notice=None):
        def read(db, company, request, revision):
            self.assertTrue(db.in_transaction)
            return hire or self.hire, scope or self.scope

        return accept_hire(self.roster, mode, notice or self.notice, read)

    def join(self):
        self.assertEqual(self.accept().status, 202)
        self.assertEqual(self.worker.run_job(self.hire.key), "succeeded")
        return self.item()

    def item(self):
        return next(x for x in self.directory.entries.values() if x.user == self.hire.user)

    def dispatch_row(self):
        row = asdict(self.hire)
        del row["manager_guid"]
        row["ad_result"] = "queued"
        return row

    def test_dispatch_only_observes_worker_and_waits_for_proof(self):
        bridge = LabDispatch(self.worker)
        row = self.dispatch_row()
        accepted = asyncio.run(bridge.accept(self.notice, row))
        self.assertEqual(accepted.status, 202)
        self.assertIsNone(asyncio.run(bridge.inspect(accepted.job)))
        self.assertEqual(len(self.directory.entries), 1)
        self.directory.offline = True
        self.assertEqual(run_hire(self.worker, accepted.job).status, "retry_wait")
        self.assertEqual(asyncio.run(bridge.inspect(accepted.job)).status, "retry_wait")
        self.now += 45
        self.directory.offline = False
        self.assertEqual(len(self.directory.entries), 1)
        result = run_hire(self.worker, accepted.job)
        self.assertEqual(result.status, "succeeded")
        self.restart()
        bridge = LabDispatch(self.worker)
        row["ad_result"] = "accepted"
        self.assertEqual(asyncio.run(bridge.accept(self.notice, row)).status, 200)
        self.assertEqual(asyncio.run(bridge.inspect(accepted.job)), result)
        self.assertEqual(len(self.directory.entries), 2)
        self.directory.entries[result.object_guid] = replace(self.item(), enabled=False)
        drift = asyncio.run(bridge.inspect(accepted.job))
        self.assertEqual(drift.status, "manual_review")
        self.assertIsNone(drift.object_guid)

    def test_dispatch_rejects_untrusted_subject_and_extra_fields(self):
        bridge = LabDispatch(self.worker)
        for change in (dict(proposer=uuid4()), dict(manager_guid=uuid4()),
                       dict(ad_result="created"), dict(revision=2), dict(company=uuid4()),
                       dict(role="dept_manager"), dict(user=self.top)):
            with self.subTest(change=list(change)):
                reply = asyncio.run(bridge.accept(self.notice, dict(self.dispatch_row(), **change)))
                self.assertIn(reply.status, (403, 409))
        with self.assertRaises(OSError):
            asyncio.run(bridge.inspect(self.head.key))
        self.assertEqual(len(self.directory.entries), 1)

    def test_dispatch_never_confirms_unfinished_or_unproven_work(self):
        bridge = LabDispatch(self.worker)
        self.assertEqual(asyncio.run(bridge.accept(self.notice, self.dispatch_row())).status, 202)
        status, token = self.roster.claim(self.hire)
        self.assertEqual(status, "leased")
        self.assertEqual(asyncio.run(bridge.inspect(self.hire.key)).status, "busy")
        self.roster.finish(self.hire.key, token, "succeeded")
        result = asyncio.run(bridge.inspect(self.hire.key))
        self.assertEqual(result.status, "manual_review")
        self.assertIsNone(result.object_guid)

    def test_dispatch_retirement_then_verified_rehire_keeps_identity(self):
        bridge = LabDispatch(self.worker)
        h = self.hire
        self.assertEqual(asyncio.run(bridge.accept(self.notice, self.dispatch_row())).status, 202)
        initial = run_hire(self.worker, h.key)
        retire = Event(h.company, h.user, uuid4(), 1, "retire", h.login, h.employee,
                       h.department, uuid4(), uuid4(), True, 2, h.first_name, h.last_name,
                       h.position, h.role, h.manager, h.hire_date)
        self.assertEqual(self.roster.approve(retire), "accepted")
        self.assertEqual(asyncio.run(bridge.inspect(h.key)).status, "not_current")
        self.assertEqual(self.worker.run_job(retire.key), "succeeded")
        self.assertFalse(self.item().enabled or self.item().groups)
        self.assertEqual(self.item().ou, self.company.retired)
        back = replace(retire, action="rehire", version=3, request=uuid4(),
                       verified_guid=initial.object_guid)
        self.assertEqual(self.roster.approve(replace(back, verified_guid=uuid4())), "rejected")
        self.assertEqual(self.roster.approve(back), "accepted")
        self.assertEqual(self.worker.run_job(back.key), "succeeded")
        self.assertEqual(self.item().guid, initial.object_guid)
        self.assertEqual(self.item().login, h.login)
        self.assertEqual(self.item().groups, h.target(self.company)[1])
        self.assertTrue(self.item().must_change)
        self.assertEqual(asyncio.run(bridge.inspect(h.key)).status, "not_current")
        self.assertEqual(len(self.directory.entries), 2)

    def test_dispatch_rechecks_lock_and_refuses_incomplete_audit(self):
        bridge = LabDispatch(self.worker)
        key = asyncio.run(bridge.accept(self.notice, self.dispatch_row())).job
        result = run_hire(self.worker, key)
        self.roster.observe_lock(result.user_id, result.object_guid, sequence=1, locked=True)
        self.assertEqual(asyncio.run(bridge.inspect(key)).status, "waiting_unlock")
        self.roster.observe_lock(result.user_id, result.object_guid, sequence=2, locked=False)
        self.assertEqual(asyncio.run(bridge.inspect(key)), result)
        with self.roster.tx() as db:
            db.execute("DELETE FROM audit WHERE job=? AND event='done_enable'", (key,))
        self.assertEqual(asyncio.run(bridge.inspect(key)).status, "manual_review")

    def test_mapping_and_first_change(self):
        image = self.join()
        h = self.hire
        self.assertEqual(dict(image.attributes), {
            "employeeID": "E1", "givenName": "Two-X", "sn": "Sample",
            "displayName": "Fixture Two", "department": "FIN", "title": "Analyst",
            "sAMAccountName": "sampletx01", "userPrincipalName": "sampletx01@fixture.invalid",
            "manager": f"CN={self.guid},OU=FIN,OU=Users,DC=fixture,DC=invalid"})
        ou, group = self.company.route("FIN")
        self.assertEqual(image.ou, ou)
        self.assertEqual(image.groups, {group, role_group(self.company, "new_hire")})
        self.assertTrue(image.enabled and image.must_change)
        state = Access(h.company, "ad", image.guid, image.guid, True, True, True, True,
                       True, False, self.today)
        def login(result):
            return evaluate(self.worker, h, state, result, self.today).status
        self.assertEqual(login("authenticated"), 403)
        self.directory.entries[image.guid] = replace(image, must_change=False)
        self.assertEqual(login("authenticated"), 200)
        for failure in ("dns", "network", "tls", "crl"):
            self.assertEqual(login(failure), 503)
        self.assertEqual(login("rejected"), 401)
        with self.roster.tx() as db:
            events = [r[0] for r in db.execute("SELECT event FROM audit WHERE job=?", (h.key,))]
        self.assertEqual(events.count("registered_join"), 1)
        self.assertNotIn("approved_join", events)
        self.assertNotIn(h.employee, str(events))

    def test_result_is_scoped_and_drift_never_rewrites_hr(self):
        self.assertEqual(run_hire(self.worker, self.head.key).status, "invalid_registration")
        key = self.accept().job
        first = run_hire(self.worker, key)
        self.assertEqual(first.status, "succeeded")
        self.assertEqual(first.user_id, self.hire.user)
        self.assertEqual(first.object_guid, self.item().guid)
        self.restart()
        self.assertEqual(run_hire(self.worker, key), first)
        self.directory.entries[first.object_guid] = replace(self.item(), groups=frozenset())
        drift = run_hire(self.worker, key)
        self.assertEqual(drift.status, "manual_review")
        self.assertIsNone(drift.object_guid)
        self.assertEqual(self.roster.load_event(key), self.hire)

    def test_changed_leader_before_registration_or_unavailable_hr(self):
        def offline(*args):
            raise ConnectionError()

        self.assertEqual(accept_hire(self.roster, "ad", self.notice, offline).status, 503)
        disabled = replace(self.head, action="disable", version=2, request=uuid4())
        self.assertEqual(self.roster.approve(disabled), "accepted")
        self.assertEqual(self.accept().status, 409)
        self.assertEqual(len(self.directory.entries), 1)

    def test_registered_delegate_keeps_actual_manager(self):
        delegate = uuid4()
        h = replace(self.hire, proposer=delegate, role="employee")
        self.assertEqual(self.accept(h).status, 403)
        self.assertEqual(self.accept(h, replace(self.scope, actor=delegate)).status, 202)
        self.assertEqual(self.worker.run_job(h.key), "succeeded")
        self.assertIn(role_group(self.company, "employee"), self.item().groups)
        self.assertIn(str(self.guid), dict(self.item().attributes)["manager"])

    def test_exclude_privileged_or_unverified_inputs(self):
        self.assertEqual(self.accept(mode="local").status, 403)
        self.assertEqual(self.accept(notice=dict(self.notice, manager_id="x")).status, 400)
        for data in (dict(role="dept_manager"), dict(role="company_admin"), dict(login="x"),
                     dict(manager_guid=uuid4()), dict(manager=self.hire.user),
                     dict(manager=uuid4()), dict(org_version="stale"), dict(employee="E0"),
                     dict(department="ENG"), dict(last_name=""), dict(display_name=" ")):
            with self.subTest(fields=list(data)):
                self.assertIn(self.accept(replace(self.hire, **data)).status, (403, 409))
        self.assertEqual(len(self.directory.entries), 1)
        self.assertEqual(self.worker.run_job(self.hire.key), "invalid_approval")

    def test_duplicate_head_or_changed_scope(self):
        self.assertEqual(self.accept(scope=replace(self.scope, org_version="v2")).status, 409)
        second = replace(self.head, user=uuid4(), request=uuid4(), employee="E2",
                         login="head2", manager=self.top)
        self.assertEqual(self.roster.approve(second), "accepted")
        self.assertEqual(self.accept().status, 409)

    def test_leader_retired_before_processing(self):
        self.assertEqual(self.accept().status, 202)
        retire = replace(self.head, action="retire", version=2, request=uuid4())
        self.assertEqual(self.roster.approve(retire), "accepted")
        self.assertEqual(self.worker.run_job(self.hire.key), "manual_review")
        self.assertEqual(len(self.directory.entries), 1)

    def test_future_hire_and_audit_failure(self):
        self.hire = replace(self.hire, hire_date=self.today + timedelta(days=1))
        with patch.object(self.roster, "record", side_effect=AuditUnavailable):
            self.assertEqual(self.accept().status, 503)
        self.assertEqual(self.accept().status, 202)
        self.assertEqual(self.worker.run_job(self.hire.key), "waiting_hire_date")
        self.assertEqual(len(self.directory.entries), 1)
        self.today = self.hire.hire_date
        self.assertEqual(self.worker.run_job(self.hire.key), "succeeded")

    def test_retirement_revokes_new_hire_group_and_fences_old_job(self):
        first = self.join()
        h = self.hire
        retire = Event(h.company, h.user, uuid4(), 1, "retire", h.login, h.employee,
                       h.department, uuid4(), uuid4(), True, 2, h.first_name, h.last_name,
                       h.position, h.role, h.manager, h.hire_date)
        self.assertEqual(self.roster.approve(retire), "accepted")
        self.assertEqual(self.worker.run_job(retire.key), "succeeded")
        self.assertEqual(run_hire(self.worker, h.key).status, "not_current")
        self.assertEqual(self.item().guid, first.guid)
        self.assertFalse(self.item().groups or self.item().enabled)
        self.assertEqual(self.item().ou, self.company.retired)
        another = replace(h, request=uuid4(), user=uuid4(), employee="E3")
        self.assertEqual(self.accept(another, notice=dict(self.notice, request_id=str(another.request))).status, 409)
        rehire = replace(h, request=uuid4())
        self.assertEqual(self.accept(rehire, notice=dict(self.notice, request_id=str(rehire.request))).status, 409)

    def test_manager_cycle_and_identity_change(self):
        with self.roster.tx() as db:
            db.execute("UPDATE lab_hr SET manager=person WHERE person=?", (str(self.top),))
        self.assertEqual(self.accept().status, 409)
        with self.roster.tx() as db:
            db.execute("UPDATE lab_hr SET manager=NULL WHERE person=?", (str(self.top),))
        key = self.accept().job
        self.directory.entries[self.guid] = replace(self.directory.entries[self.guid], user=uuid4())
        self.assertEqual(run_hire(self.worker, key).status, "manual_review")
        self.assertEqual(len(self.directory.entries), 1)

    def test_ambiguous_fixture_role_groups_stop_registration(self):
        from ad_worker.lab_policy import role_routes
        routes = role_routes(self.company)
        routes["new_hire"] = routes["dept_manager"]
        with patch("ad_worker.lab_policy.role_routes", return_value=routes):
            self.assertEqual(self.accept().status, 409)
        self.assertEqual(len(self.directory.entries), 1)

    def test_same_delivery_and_login_race(self):
        with ThreadPoolExecutor(2) as pool:
            statuses = list(pool.map(lambda _: self.accept().status, range(2)))
        self.assertEqual(sorted(statuses), [200, 202])
        conflict = replace(self.hire, user=uuid4(), employee="E2", request=uuid4())
        self.assertEqual(self.accept(conflict, notice=dict(self.notice, request_id=str(conflict.request))).status, 409)
        self.assertEqual(self.accept(replace(self.hire, title="Other")).status, 409)
        for _ in range(2):
            self.assertEqual(self.worker.run_job(self.hire.key), "succeeded")
        self.assertEqual(len(self.directory.entries), 2)

    def test_group_denial_after_creation_then_proven_recovery(self):
        self.assertEqual(self.accept().status, 202)
        h = self.hire
        self.directory.reject_step = "add_" + sorted(h.target(self.company)[1])[-1].hex
        self.assertEqual(self.worker.run_job(h.key), "manual_review")
        partial = self.item()
        self.assertFalse(partial.enabled)
        self.assertEqual(len(partial.groups), 1)
        self.restart()
        self.directory.reject_step = None
        self.worker.confirm_refusal(h)
        self.assertEqual(self.worker.run_job(h.key), "succeeded")
        self.assertEqual(self.item().guid, partial.guid)
        self.assertEqual(self.item().groups, h.target(self.company)[1])

    def test_offline_and_lost_create_reply(self):
        self.assertEqual(self.accept().status, 202)
        self.directory.offline = True
        self.assertEqual(self.worker.run_job(self.hire.key), "retry_wait")
        self.now += 45
        self.directory.offline = False
        self.directory.lose_reply = "create_disabled"
        self.assertEqual(self.worker.run_job(self.hire.key), "manual_review")
        original = self.item()
        self.restart()
        self.worker.confirm_receipt(self.hire)
        self.assertEqual(self.worker.run_job(self.hire.key), "succeeded")
        self.assertEqual(self.item().guid, original.guid)
        self.assertEqual(len(self.directory.entries), 2)
