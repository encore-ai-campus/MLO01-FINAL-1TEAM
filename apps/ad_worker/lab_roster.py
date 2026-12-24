"""Durable synthetic approvals using the existing pilot journal's SQLite transaction."""
import sqlite3
from uuid import UUID

from .journal import Journal, fingerprint
from .lab_policy import ALLOWED, STATES, Event, installation


class Roster(Journal):
    """One lab per journal. HR decisions are supplied again on replay and checked by digest."""

    def __init__(self, path, company, top: UUID, **kwargs):
        if company != installation(company.key) or not top.int:
            raise ValueError("isolated fixture required")
        super().__init__(path, **kwargs)
        self.company, self.top = company, top
        with self.tx() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS lab_installation(
                singleton INTEGER PRIMARY KEY CHECK(singleton=1), company TEXT, top TEXT)""")
            identity = str(company.key), str(top)
            db.execute("INSERT OR IGNORE INTO lab_installation VALUES(1,?,?)", identity)
            if tuple(db.execute("SELECT company,top FROM lab_installation").fetchone()) != identity:
                raise ValueError("different installation")
            db.execute("""CREATE TABLE IF NOT EXISTS lab_hr(
                person TEXT PRIMARY KEY, employee TEXT UNIQUE COLLATE NOCASE NOT NULL,
                login TEXT UNIQUE COLLATE NOCASE NOT NULL, manager TEXT, state TEXT NOT NULL,
                version INTEGER NOT NULL, job TEXT UNIQUE NOT NULL, digest TEXT NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS lab_approvals(
                job TEXT PRIMARY KEY, person TEXT NOT NULL, version INTEGER NOT NULL,
                digest TEXT NOT NULL, proposer TEXT NOT NULL, approver TEXT NOT NULL,
                decision_at REAL NOT NULL, CHECK(proposer <> approver), UNIQUE(person, version))""")

    @staticmethod
    def person(db, user):
        return db.execute("SELECT * FROM lab_hr WHERE person=?", (str(user),)).fetchone()

    def check_manager(self, db, e):
        if (e.manager is None) != (e.user == self.top):
            raise ValueError("only the installed head has no manager")
        if STATES[e.action] != "active":
            return  # an unavailable manager must not delay revocation
        seen, cursor = {str(e.user)}, e.manager
        while cursor is not None:
            parent = self.person(db, cursor)
            if not parent or parent["state"] != "active" or str(cursor) in seen:
                raise ValueError("unavailable or circular manager")
            seen.add(str(cursor))
            cursor = parent["manager"]

    def approve(self, e: Event):
        """Simulate a trusted DB commit. The version also invalidates all earlier sessions."""
        e.validate(self.company)
        with self.tx() as db:
            db.execute("SAVEPOINT decision")
            try:
                return self._approve(db, e)
            except (ValueError, sqlite3.IntegrityError):
                db.execute("ROLLBACK TO decision")
                self.record(db, e.key, "approval_conflict")
                return "rejected"

    def _approve(self, db, e):
        old = self.person(db, e.user)
        digest = fingerprint(e)
        if old and old["digest"] == digest:
            return "duplicate"
        if e.action not in ALLOWED[old["state"] if old else None]:
            raise ValueError("invalid lifecycle transition")
        if old:
            if (e.version <= old["version"] or old["login"] != e.login
                    or old["employee"] != e.employee or old["job"] == e.key):
                raise ValueError("identity or version mismatch")
            if e.action not in ("leave", "disable", "retire"):
                success = db.execute("SELECT status FROM work WHERE job=?", (old["job"],)).fetchone()
                if not success or success[0] != "succeeded":
                    raise ValueError("previous transition incomplete")
        if db.execute("SELECT 1 FROM work WHERE job=?", (e.key,)).fetchone():
            raise ValueError("event key already consumed")
        if e.action == "rehire" and self.mapping(db, e) != str(e.verified_guid):
            raise ValueError("rehire proof mismatch")
        self.check_manager(db, e)
        db.execute("INSERT INTO lab_approvals VALUES(?,?,?,?,?,?,?)",
                   (e.key, str(e.user), e.version, digest, str(e.proposer), str(e.approver), self.clock()))
        db.execute("""INSERT INTO lab_hr VALUES(?,?,?,?,?,?,?,?)
          ON CONFLICT(person) DO UPDATE SET manager=excluded.manager, state=excluded.state,
          version=excluded.version, job=excluded.job, digest=excluded.digest""",
                   (str(e.user), e.employee, e.login, str(e.manager) if e.manager else None,
                    STATES[e.action], e.version, e.key, digest))
        self.record(db, e.key, "approved_" + e.action)
        if old:
            self.record(db, e.key, "previous_sessions_invalidated")
        return "accepted"

    @staticmethod
    def mapping(db, e):
        row = db.execute("SELECT guid FROM identity_map WHERE owner=?",
                         (f"{e.company}/{e.user}",)).fetchone()
        return row[0] if row else None

    def current(self, e):
        with self.tx() as db:
            row = self.person(db, e.user)
            return bool(row and row["digest"] == fingerprint(e))

    def session_current(self, user, version):
        """An additional deny gate. Never sufficient to issue a cookie or grant a document."""
        with self.tx() as db:
            row = db.execute("""SELECT 1 FROM lab_hr h JOIN work w ON h.job=w.job AND h.digest=w.digest
              WHERE h.person=? AND h.version=? AND h.state='active' AND w.status='succeeded'""",
                             (str(user), version)).fetchone()
            return bool(row)
