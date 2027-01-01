"""Only synthetic spellings, identities and installation data."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import sqlite3
import unittest
from unittest.mock import patch
from uuid import uuid4

import test_ad_lifecycle_lab as lab
from ad_worker.lab_roster import AuditUnavailable
from ad_worker.login_id import approve_named, candidates, NeedsReview
from ad_worker.pilot_ldap import Scope
from ad_worker.worker import Review


class NamedTest(unittest.TestCase):
    def setUp(self):
        self.t = t = lab.LabTest()
        self.addCleanup(t.doCleanups)
        t.setUp()
        self.e = replace(t.event, last_name='Example', first_name='Blue-Sky', login='')

    def reserve(self, e, blocked=frozenset()):
        return approve_named(self.t.hr, e, excluded=blocked)

    def another(self, index):
        return replace(self.e, request=uuid4(), user=uuid4(), employee=f'S{index}')

    def test_spelling_and_sequence(self):
        self.assertEqual(next(candidates('Sample', 'North')), 'samplen01')
        self.assertEqual(next(candidates('EXample', 'Blue Sky')), 'examplebs01')
        names = list(candidates('Example', 'Blue-Sky'))
        self.assertEqual((len(set(names)), names[0], names[-1]), (99, 'examplebs01', 'examplebs99'))
        self.assertEqual(len(next(candidates('x'*16, 'A-B'))), 20)
        for pair in [('x'*17, 'A-B'), ('', 'X'), ('Two Parts', 'X'), ('Example', ''),
                     ('Example', 'A--B'), ('Example', 'A  B'), ('Example', 'A1'), ('Example', '가'),
                     ('Example', 'A.'), ('Example', 'Å'), ('Example', 'A\n')]:
            with self.subTest(pair=pair), self.assertRaises(NeedsReview):
                candidates(*pair)

    def test_blocked_and_exhausted(self):
        self.assertEqual(self.reserve(self.e, frozenset({'EXAMPLEBS01'}))[1].login, 'examplebs02')
        with self.assertRaises(NeedsReview):
            self.reserve(self.another(1), frozenset(candidates('Example', 'Blue-Sky')))
        self.assertEqual(self.reserve(self.another(2))[1].login, 'examplebs01')

    def test_reject_caller_login_and_wrong_company_or_mode(self):
        for changes in [dict(login='chosen'), dict(approved=False), dict(company=uuid4()), dict(action='change')]:
            with self.assertRaises(NeedsReview):
                self.reserve(replace(self.e, **changes))
        with patch.object(self.t.hr, 'company', replace(self.t.co, mode='local')):
            with self.assertRaises(NeedsReview):
                self.reserve(self.e)
        with self.assertRaises(NeedsReview):
            self.reserve(self.e, None)

    def test_concurrent_different_people_and_restart(self):
        events = [self.another(i) for i in range(12)]
        with ThreadPoolExecutor(max_workers=6) as pool:
            rows = list(pool.map(self.reserve, events))
        self.assertEqual({e.login for _, e in rows}, {f'examplebs{i:02}' for i in range(1,13)})
        self.t.restart()
        self.assertEqual(self.reserve(events[0]), ('duplicate', rows[0][1]))
        self.assertEqual(self.reserve(self.e)[1].login, 'examplebs13')

    def test_concurrent_replay_one_approval(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            rows = list(pool.map(self.reserve, [self.e]*8))
        self.assertEqual([status for status, _ in rows].count('accepted'), 1)
        self.assertEqual({e.login for _, e in rows}, {'examplebs01'})
        self.assertEqual(self.t.audit(rows[0][1]).count('approved_join'), 1)
        with self.assertRaises(ValueError):
            self.reserve(replace(self.e, first_name='Black-Sea'))

    def test_audit_rollback_and_employee_conflict(self):
        with patch.object(self.t.hr, 'record', side_effect=AuditUnavailable()), self.assertRaises(AuditUnavailable):
            self.reserve(self.e)
        self.assertEqual(self.reserve(self.e)[1].login, 'examplebs01')
        with self.assertRaises(sqlite3.IntegrityError):
            self.reserve(replace(self.another(1), employee=self.e.employee.lower()))
        self.assertEqual(self.reserve(self.another(2))[1].login, 'examplebs02')

    def test_retire_name_lock_and_proven_rehire(self):
        t = self.t
        _, joined = self.reserve(self.e)
        self.assertEqual(t.hr.load_event(joined.key), joined)
        self.assertEqual(t.worker.run_job(joined.key), 'succeeded')
        first = next(x for x in t.directory.entries.values() if x.user==joined.user)
        self.assertEqual(first.upn, joined.login+'@'+t.co.suffix)
        self.assertEqual(first.login, 'examplebs01')
        retired = t.next_event(joined,'retire')
        self.assertFalse(t.run_event(retired).enabled)
        t.restart()
        self.assertEqual(self.reserve(self.another(3))[1].login,'examplebs02')
        back = t.next_event(retired,'rehire',login='',last_name='Other',verified_guid=uuid4())
        for invalid in (back, replace(back,verified_guid=None), replace(back,user=uuid4()),
                        replace(back,employee='OTHER',verified_guid=first.guid)):
            with self.assertRaises(ValueError):
                self.reserve(invalid)
        _, returned = self.reserve(replace(back, verified_guid=first.guid))
        self.assertEqual(returned.login, first.login)
        self.assertEqual(t.worker.run_job(returned.key), 'succeeded')
        self.assertTrue(t.directory.read(first.guid).enabled)
        self.assertEqual(len(t.directory.entries), 2)  # includes the original synthetic manager

    def test_live_pilot_scope_not_expanded(self):
        _, joined = self.reserve(self.e)
        scope = Scope(self.t.co, 'OU=ProvisioningTest,OU=Sample,DC=fixture,DC=invalid', uuid4(), 'p3t000001x')
        with self.assertRaises(Review):
            scope.subject(joined)
