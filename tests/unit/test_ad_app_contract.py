"""APP boundary tests with synthetic approvals and a recording transaction only."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

from ad_worker.app_contract import (
    LOCK_USER, REVOKE, accept_notice, login_response, revoke_in_hr_transaction,
)
from ad_worker.lab_access import Outcome
from ad_worker.lab_policy import Event, installation
from ad_worker.lab_roster import AuditUnavailable, Roster


class ContractTest(unittest.TestCase):
    def setUp(self):
        self.company = installation(uuid4())
        self.user = uuid4()
        self.e = Event(self.company.key, self.user, uuid4(), 1, "join", "helper", "E1", "ENG",
                       uuid4(), uuid4(), True, 1, "Test", "Sample", "P1", "employee", None,
                       date(2026, 12, 1))
        self.notice = {"request_id": str(self.e.request), "revision": 1}
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.hr = Roster(Path(tmp.name) / "test.db", self.company, self.user)

    def send(self, event):
        return accept_notice(self.hr, "ad", self.notice, lambda *_: event)

    def test_notice_input_is_a_pointer_only(self):
        resolver = Mock()
        for extra in ({"role": "dept_manager"}, {"provider": "ad"}, {"revision": True},
                      {"user_id": str(self.user)}, {"request_id": "not-a-uuid"}):
            result = accept_notice(self.hr, "ad", self.notice | extra, resolver)
            self.assertEqual(result.status, 400)
        self.assertEqual(accept_notice(self.hr, "local", self.notice, resolver).status, 403)
        resolver.assert_not_called()

    def test_no_client_or_cross_company_approval(self):
        for changes in ({"company": uuid4()}, {"approved": False}, {"revision": 2}, {"request": uuid4()}):
            self.assertEqual(self.send(replace(self.e, **changes)).status, 403)
        self.assertEqual(self.send(replace(self.e, login="bad@id")).status, 409)
        down = Mock(side_effect=TimeoutError)
        self.assertEqual(accept_notice(self.hr, "ad", self.notice, down).status, 503)
        self.assertEqual(self.send(self.e).status, 202)

    def test_concurrent_same_notice_one_audit_and_job(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            replies = list(pool.map(self.send, [self.e] * 4))
        self.assertEqual(sorted(r.status for r in replies), [200, 200, 200, 202])
        self.assertEqual({r.job for r in replies}, {self.e.key})
        with self.hr.tx() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM lab_approvals").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM audit WHERE event='approved_join'").fetchone()[0], 1)

    def test_changed_action_cannot_reuse_revision(self):
        self.assertEqual(self.send(self.e).status, 202)
        self.assertEqual(self.send(replace(self.e, version=2, action="retire")).status, 409)
        self.assertEqual(self.send(replace(self.e, user=uuid4(), login="other", employee="E2")).status, 409)
        retirement = replace(self.e, request=uuid4(), version=2, action="retire")
        self.assertEqual(self.hr.approve(retirement), "accepted")
        self.assertEqual(self.send(self.e).status, 200)
        self.assertFalse(self.hr.current(self.e))

    def test_approved_but_unaudited_is_not_accepted(self):
        self.hr.record = Mock(side_effect=AuditUnavailable())
        self.assertEqual(self.send(self.e).status, 503)
        with self.hr.tx() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM lab_approvals").fetchone()[0], 0)

    def test_single_provider_never_falls_back(self):
        for outcome in (None, Outcome(503, "unavailable"), Outcome(200, "invalid_gate", 1)):
            self.assertEqual(login_response("ad", outcome).code, "AUTH_UNAVAILABLE")
        self.assertEqual(login_response("local", None).code, "existing_local_handler")
        self.assertEqual(login_response("both", None).status, 503)
        for code in (401, 403):
            self.assertEqual(login_response("ad", Outcome(code, "deny")).status, code)
        ok = Outcome(200, "continue_existing_auth_context", 0)
        self.assertEqual(login_response("ad", ok).code, "session_commit_required")

    def revoke(self, *, transaction=True, ad=True, current=True, audit=True, count=1):
        self.conn = Mock(is_in_transaction=Mock(return_value=transaction),
                         execute=AsyncMock(side_effect=["SELECT 1", f"UPDATE {count}"]),
                         fetchval=AsyncMock(return_value=ad))
        self.audit = AsyncMock(return_value=audit)
        return asyncio.run(revoke_in_hr_transaction(
            self.conn, self.company, replace(self.e, action="retire", version=2),
            AsyncMock(return_value=current), self.audit))

    def test_lock_and_revoke_one_ad_user_under_app_transaction(self):
        self.assertTrue(self.revoke())
        self.assertEqual(self.conn.execute.await_args_list[0].args,
                         (LOCK_USER, f"upmutok-login-user:{self.user}"))
        self.conn.execute.assert_awaited_with(REVOKE, self.user)
        self.assertFalse(self.revoke(count=0))
        self.assertFalse(self.audit.await_args.args[-1])

    def test_missing_transaction_provider_and_replay_denied(self):
        for flags in ({"transaction": False}, {"current": False}, {"ad": False}):
            with self.assertRaises(ValueError):
                self.revoke(**flags)
            self.assertLessEqual(self.conn.execute.await_count, 1)
            self.audit.assert_not_awaited()

    def test_revocation_audit_or_cardinality_failure_propagates(self):
        with self.assertRaises(AuditUnavailable):
            self.revoke(audit=False)
        with self.assertRaises(ValueError):
            self.revoke(count=2)
