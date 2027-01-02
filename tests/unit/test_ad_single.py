"""One synthetic identity. No external bind or operation on a live directory."""
from dataclasses import replace
from datetime import date
from unittest.mock import patch, Mock
import unittest
from uuid import uuid4

import test_ad_queue as db
from ad_worker import ad_login as login
from ad_worker.lab_policy import installation
from ad_worker.pilot_ldap import BindDenied, Scope
from ad_worker.queue_store import Queue
from ad_worker.single import Target, OneFixture, run_one, rehearsal
from ad_worker.worker import Entry, Review


class SingleTest(unittest.TestCase):
    def setUp(self):
        fixture = db.QueueTest()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.d = d = fixture.d
        p = installation(d.company)
        self.q = Queue(p, fixture.j, fixture.db)
        scope = Scope(p, "OU=ProvisioningTest,OU=Sample,DC=fixture,DC=invalid", uuid4(), d.login[:-2])
        ou, group = p.route(d.department)
        self.t = Target(scope, d.user, uuid4(), d.login, d.employee, d.department, ou, group)
        self.base = Entry(self.t.guid, d.company, d.user, d.login, d.employee, ou, frozenset(),
                          False, False, True)
        self.one = OneFixture(self.t, self.base)

    def test_only_requested_identity_from_queue(self):
        other = replace(self.d, user=uuid4(), request=uuid4(), login="p3t000001x02", employee="P3T000001X02")
        self.q.enqueue(other)
        self.q.enqueue(self.d)
        with self.assertRaises(Review):
            run_one(self.q, self.one, other)
        self.assertEqual(run_one(self.q, self.one, self.d), 'succeeded')
        self.assertEqual(run_one(self.q, self.one, self.d), 'not_claimed')
        with self.q.transaction() as query:
            self.assertEqual(query("SELECT state FROM pilot_decision WHERE job=?", (other.key,)).fetchone(),
                             ('queued',))
        self.assertEqual(self.one.history, ['group','require_change','enable'])
        self.assertEqual(self.one.item.guid, self.t.guid)
        self.assertEqual(self.one.item.groups, {self.t.group})
        self.assertTrue(self.one.item.enabled and self.one.item.must_change)
        self.one.restore()
        self.one.restore()
        self.assertEqual(self.one.item, self.base)
        self.assertEqual(self.one.history.count('restored'), 1)

    def test_expected_snapshot_checked_inside_claim(self):
        self.q.enqueue(self.d)
        with self.assertRaises(ValueError):
            run_one(self.q, self.one, replace(self.d, approver=uuid4()))
        self.assertFalse(self.one.history)
        self.assertEqual(run_one(self.q, self.one, self.d), 'succeeded')

    def test_interruption_after_enable_restores_subject_and_replay_is_closed(self):
        self.q.enqueue(self.d)
        with self.assertRaises(InterruptedError):
            with rehearsal(self.q, self.t, self.base, self.d) as (status, subject):
                self.assertEqual(status, 'succeeded')
                self.assertTrue(subject.item.enabled)
                raise InterruptedError()
        self.assertTrue(subject.closed)
        self.assertEqual(subject.item, self.base)
        with rehearsal(self.q, self.t, self.base, self.d) as (status, again):
            self.assertEqual(status, 'not_claimed')
            self.assertEqual(again.item, self.base)

    def test_unexpected_membership_is_not_silently_erased(self):
        self.q.enqueue(self.d)
        unexpected = uuid4()
        with self.assertRaises(Review):
            with rehearsal(self.q, self.t, self.base, self.d) as (_, subject):
                subject.item = replace(subject.item, groups=subject.item.groups | {unexpected})
        self.assertFalse(subject.item.enabled)
        self.assertTrue(subject.closed)
        self.assertIn(unexpected, subject.item.groups)

    def test_failure_recovery_preserves_disabled_original(self):
        self.q.enqueue(self.d)
        def stop(_):
            raise TimeoutError()
        self.one.initialize_and_require_change = stop
        self.assertEqual(run_one(self.q, self.one, self.d), 'manual_review')
        self.assertFalse(self.one.item.enabled)
        self.assertTrue(self.one.item.groups)
        self.one.restore()
        self.assertEqual(self.one.item, self.base)
        with self.assertRaises(Review):
            run_one(self.q, self.one, self.d)

    def test_wrong_guid_or_unapproved_scope_stops(self):
        for item in [replace(self.base, guid=uuid4()), replace(self.base, enabled=True),
                     replace(self.base, groups=frozenset({uuid4()}))]:
            with self.assertRaises(Review):
                OneFixture(self.t, item)
        for subject in [replace(self.d, department='FIN'), replace(self.d, employee='OTHER'),
                        replace(self.d, action='retire')]:
            with self.assertRaises(Review):
                run_one(self.q, self.one, subject)
        self.assertFalse(self.one.history)


class LoginTest(unittest.TestCase):
    def setUp(self):
        f = SingleTest()
        self.addCleanup(f.doCleanups)
        f.setUp()
        self.target = f.t
        self.day = date(2026, 12, 30)
        self.record = login.Snapshot(f.d, f.t.guid, True, True, True, self.day, None, 3)
        self.endpoint = login.Endpoint('dc.fixture.invalid', 'unused', 'a'*64, 'b'*64,
                                       'fixture-auth', 'fixture-worker')
        self.lookup, self.subject = Mock(), Mock()
        self.mocks = {}
        for name in ['bind', 'attrs', 'check_role_mount','PilotDirectory']:
            scope = patch.object(login, name)
            self.mocks[name] = scope.start()
            self.addCleanup(scope.stop)
        self.mocks['bind'].side_effect = [self.lookup, self.subject]
        self.mocks['attrs'].return_value = {'objectguid':[f.t.guid.bytes_le]}
        self.mocks['check_role_mount'].return_value.read_text.return_value = 'synthetic-service'
        self.directory = self.mocks['PilotDirectory'].return_value
        self.directory._identity.return_value = ('CN=synthetic', f.t.ou, {
            'department':[b'HR'], 'useraccountcontrol':[b'512'], 'pwdlastset':[b'1']
        }, {f.t.group})

    def attempt(self, load=None, password='synthetic-user'):
        return login.authenticate(self.target, self.endpoint, load or (lambda *_: self.record),
                                  self.target.login, password, self.day)

    def test_auth_only_projection_and_separate_user_bind(self):
        self.assertEqual(self.attempt(), login.Outcome(200, 'continue_existing_auth_context', 3))
        self.mocks['check_role_mount'].assert_called_once_with('auth')
        calls = self.mocks['bind'].call_args_list
        self.assertEqual([c.args[-2] for c in calls], ['fixture-auth@fixture.invalid','CN=synthetic'])
        self.assertNotEqual(calls[0].args[-1], calls[1].args[-1])
        self.lookup.unbind.assert_called_once()
        self.subject.unbind.assert_called_once()

    def test_empty_and_ineligible_never_bind(self):
        for value in ('', None, 'x\x00y'):
            self.assertEqual(self.attempt(password=value).status, 401)
        for name, value in [('approved', False), ('active', False), ('ready', False),
                            ('ends', self.day), ('mapped_guid', uuid4())]:
            self.assertEqual(self.attempt(lambda *_: replace(self.record, **{name:value})).status, 403)
        self.mocks['bind'].assert_not_called()

    def test_lock_or_retirement_between_reads(self):
        self.assertEqual(self.attempt(Mock(side_effect=[self.record, replace(self.record, epoch=4)])).status,403)

    def test_mismatched_subject(self):
        self.mocks['attrs'].return_value = {'objectguid':[uuid4().bytes_le]}
        self.assertEqual(self.attempt().status, 403)

    def test_local_install_and_untrusted_endpoint_do_not_bind(self):
        scope = self.target.scope
        local = replace(scope.policy, mode='local')
        before = self.target
        self.target = replace(before, scope=Mock(policy=local))
        self.assertEqual(self.attempt().status, 403)
        self.target = before
        self.endpoint = replace(self.endpoint, host='other.invalid')
        self.assertEqual(self.attempt().status, 503)
        self.mocks['bind'].assert_not_called()

    def test_conflicting_role_projection_fails_closed(self):
        self.mocks['check_role_mount'].side_effect = ValueError()
        self.assertEqual(self.attempt().status, 503)
        self.mocks['bind'].assert_not_called()

    def test_same_service_identity_never_binds(self):
        self.endpoint = replace(self.endpoint, worker_login=self.endpoint.auth_login)
        self.assertEqual(self.attempt().status, 503)
        self.mocks['bind'].assert_not_called()

    def test_initial_change_or_disabled_or_wrong_group(self):
        dn, ou, row, groups = self.directory._identity.return_value
        for attrs, membership in [(dict(row, pwdlastset=[b'0']), groups),
                                  (dict(row, useraccountcontrol=[b'514']), groups), (row, set())]:
            self.directory._identity.return_value = dn, ou, attrs, membership
            self.mocks['bind'].side_effect = [self.lookup]
            self.assertEqual(self.attempt().status,403)

    def test_user_denied_and_service_failure_distinct(self):
        self.mocks['bind'].side_effect = [self.lookup, BindDenied()]
        self.assertEqual(self.attempt().status,401)
        for error in [BindDenied(), TimeoutError(), ConnectionError(), OSError('private diagnostic')]:
            self.mocks['bind'].side_effect = error
            self.assertEqual(self.attempt(),login.Outcome(503,'unavailable'))
        self.assertEqual(self.mocks['bind'].call_count,6)
