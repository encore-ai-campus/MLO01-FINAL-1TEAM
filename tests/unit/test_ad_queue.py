"""Only synthetic data. PostgreSQL cases use a private Unix socket with a dedicated schema."""
from dataclasses import replace
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from uuid import uuid4

from test_ad_worker import SyntheticDirectory
from ad_worker.policy import Company, DEPARTMENTS, Decision
from ad_worker.journal import Journal
from ad_worker.pilot_ldap import Scope, Review, PilotDirectory
from ad_worker.queue_store import Queue


class QueueTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.now = 200
        self.j = Journal(Path(temp.name)/"state", lambda: self.now)
        self.p = Company(uuid4(), "ad", "example.invalid",
                         tuple((dept, uuid4(), uuid4()) for dept in DEPARTMENTS), uuid4())
        self.d = Decision(self.p.key, uuid4(), uuid4(), 1, "join", "p3t000001x01",
                          "P3T000001X01", "HR", uuid4(), uuid4(), True, 1)
        self.s = SyntheticDirectory()
        self.db = None
        self.errors = (sqlite3.IntegrityError,)
        if os.environ.get("PILOT_TEST_SOCKET"):
            import psycopg
            sock = Path(os.environ["PILOT_TEST_SOCKET"]).resolve()
            self.assertEqual(sock.parent, Path("/tmp"))
            self.assertTrue(sock.name.startswith("p3db."))
            self.db = lambda: psycopg.connect(host=str(sock), dbname="pilot",
                                               options="-c search_path=ad_pilot")
            self.errors += (psycopg.IntegrityError,)
        self.q = Queue(self.p, self.j, self.db)
        self.q.initialize()

    def test_durable_at_most_once(self):
        self.assertTrue(self.q.enqueue(self.d))
        self.assertFalse(self.q.enqueue(self.d))
        self.assertEqual(self.q.run(self.d.key, self.s), "succeeded")
        other = Queue(self.p, self.j, self.db)
        self.assertEqual(other.run(self.d.key, self.s), "not_claimed")
        self.assertEqual(self.s.actions.count("create"), 1)
        with self.q.transaction() as sql:
            self.assertEqual(sql("SELECT count(*) FROM pilot_event WHERE job=?", (self.d.key,)).fetchone()[0], 3)

    def test_approval_and_id_reservations(self):
        self.q.enqueue(self.d)
        for d in (replace(self.d, approved=False), replace(self.d, login="other"),
                  replace(self.d, department="FIN")):
            with self.assertRaises(ValueError):
                self.q.enqueue(d)
        for args in (dict(employee="DIFF"), dict(login="new")):
            with self.assertRaises(self.errors):
                self.q.enqueue(replace(self.d, user=uuid4(), request=uuid4(), **args))

    def test_revoke_during_claim(self):
        self.q.enqueue(self.d)
        def revoke(d, upn):
            self.q.revoke(self.d.key)
            return True
        self.s.identifiers_free = revoke
        self.assertEqual(self.q.run(self.d.key, self.s), "lease_lost")
        self.assertFalse(self.s.actions)

    def test_newer_decision(self):
        self.q.enqueue(self.d)
        _, token = self.q.claim(self.d.key)
        self.q.enqueue(replace(self.d, request=uuid4(), version=2, action="disable"))
        self.assertFalse(self.q.current(self.d, token))
        self.assertIsNone(self.q.claim(self.d.key))

    def test_restart_and_retry(self):
        self.q.enqueue(self.d)
        self.q.claim(self.d.key)
        self.now += 130
        self.s.read_error = ConnectionError()
        self.assertEqual(self.q.run(self.d.key, self.s), "retry_wait")
        self.assertIsNone(self.q.claim(self.d.key))
        self.now += 50
        self.s.read_error = None
        restarted = Queue(self.p, Journal(self.j.path, lambda: self.now), self.db)
        self.assertEqual(restarted.run(self.d.key, self.s), "succeeded")
        self.assertEqual(self.s.actions.count("create"), 1)

    def test_lost_reply_no_replay(self):
        self.q.enqueue(self.d)
        self.s.failure = "create"
        self.assertEqual(self.q.run(self.d.key, self.s), "manual_review")
        self.assertEqual(self.q.run(self.d.key, self.s), "not_claimed")
        self.assertEqual(self.s.actions, ["create"])

    def test_pilot_scope(self):
        scope = Scope(self.p, "OU=ProvisioningTest,OU=Sample,DC=example,DC=invalid", uuid4(), "p3t000001x")
        scope.subject(self.d)
        for value in ("p3t000001x12", "real", "p3t000001x00"):
            with self.assertRaises(Review):
                scope.subject(replace(self.d, login=value, employee=value.upper()))
        with self.assertRaises(Review):
            replace(scope, root=scope.root.split(",", 1)[1])
        with self.assertRaises(Review):
            scope.group(uuid4())
        with self.assertRaises(Review):
            scope.ou(uuid4())

    def test_external_creation_receipt_is_required(self):
        scope = Scope(self.p, "OU=ProvisioningTest,OU=Sample,DC=example,DC=invalid", uuid4(), "p3t000001x")
        port = PilotDirectory(None, scope, self.d)
        port.current = lambda d: True
        self.q.enqueue(self.d)
        self.assertEqual(self.q.run(self.d.key, port), "manual_review")
        with self.assertRaises(Review):
            port.create_disabled(self.d, self.p.route("HR")[0], "unused")

    def test_link_disabled_is_exact_and_idempotent(self):
        ou = self.p.route("HR")[0]
        g = self.s.create_disabled(self.d, ou, self.d.login+"@"+self.p.suffix)
        scope = Scope(self.p, "OU=ProvisioningTest,OU=Sample,DC=example,DC=invalid", uuid4(), "p3t000001x")
        broker = PilotDirectory(None, scope, self.d, expected_disabled=g)
        broker.read = self.s.read
        broker._matches = lambda d, name: [g, uuid4()]
        with self.assertRaises(Review):
            broker.verified_disabled(self.d, ou, "unused")
        broker._matches = lambda d, name: [g]
        self.s.verified_disabled = broker.verified_disabled
        self.q.enqueue(self.d)
        self.assertEqual(self.q.run(self.d.key, self.s), "succeeded")
        self.assertEqual(self.q.run(self.d.key, self.s), "not_claimed")
        self.assertEqual(self.s.actions.count("create"), 1)
        with self.assertRaises(Review):
            broker.verified_disabled(self.d, ou, "unused")
