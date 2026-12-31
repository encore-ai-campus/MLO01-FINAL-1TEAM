"""Durable synthetic approvals using the existing pilot journal's SQLite transaction."""
from dataclasses import asdict
from datetime import date, datetime, timedelta, timezone
import json
import sqlite3
from uuid import UUID

from .journal import Journal, fingerprint
from .lab_hire import RegisteredHire
from .lab_policy import ALLOWED, STATES, Event, installation


def kst_today():
    return datetime.now(timezone(timedelta(hours=9))).date()


class AuditUnavailable(RuntimeError):
    """Stop work. An unconfirmed directory mutation must be reconciled separately."""


class Roster(Journal):
    """One lab per journal. Reload approved snapshots by job key and verify their digest."""

    def __init__(self, path, company, top: UUID, *, today=kst_today, **kwargs):
        if company != installation(company.key) or not top.int:
            raise ValueError("isolated fixture required")
        super().__init__(path, **kwargs)
        self.company, self.top = company, top
        self.today = today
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
                version INTEGER NOT NULL, job TEXT UNIQUE NOT NULL, digest TEXT NOT NULL,
                hire_date TEXT NOT NULL)""")
            if "hire_date" not in {r["name"] for r in db.execute("PRAGMA table_info(lab_hr)")}:
                raise ValueError("legacy fixture: use a fresh lab journal with verified dates")
            db.execute("""CREATE TABLE IF NOT EXISTS lab_hold(
                person TEXT PRIMARY KEY, digest TEXT NOT NULL, blocked_at REAL NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS lab_security(
                person TEXT PRIMARY KEY, sequence INTEGER NOT NULL, locked INTEGER NOT NULL,
                epoch INTEGER NOT NULL, CHECK(locked IN (0,1)))""")
            # Synthetic HR data lives outside the audit log. Never persist credentials.
            db.execute("""CREATE TABLE IF NOT EXISTS lab_payload(
                job TEXT PRIMARY KEY, body TEXT NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS lab_approvals(
                job TEXT PRIMARY KEY, person TEXT NOT NULL, version INTEGER NOT NULL,
                digest TEXT NOT NULL, proposer TEXT NOT NULL, approver TEXT NOT NULL,
                decision_at REAL NOT NULL, CHECK(proposer <> approver), UNIQUE(person, version))""")

    def record(self, db, key, event):
        try:
            super().record(db, key, event)
        except sqlite3.DatabaseError as error:
            raise AuditUnavailable("audit unavailable") from error

    @staticmethod
    def hold(db, user):
        return db.execute("SELECT digest FROM lab_hold WHERE person=?", (str(user),)).fetchone()

    @staticmethod
    def person(db, user):
        return db.execute("SELECT *, employee AS employee_no FROM lab_hr WHERE person=?",
                          (str(user),)).fetchone()

    def check_manager(self, db, e):
        if (e.manager is None) != (e.user == self.top):
            raise ValueError("only the installed head has no manager")
        if STATES[e.action] != "active":
            return  # an unavailable manager must not delay revocation
        seen, cursor = {str(e.user)}, e.manager
        while cursor is not None:
            parent = self.person(db, cursor)
            if (not parent or parent["state"] != "active" or str(cursor) in seen
                    or parent["hire_date"] > max(e.hire_date, self.today()).isoformat()
                    or self.hold(db, cursor)):
                raise ValueError("unavailable or circular manager")
            seen.add(str(cursor))
            cursor = parent["manager"]

    def approve(self, e: Event):
        """Simulate a trusted DB commit. The version also invalidates all earlier sessions."""
        if type(e) is not Event:
            raise TypeError("synthetic event required")
        e.validate(self.company)
        with self.tx() as db:
            hold = self.hold(db, e.user)
            if hold and hold["digest"] != fingerprint(e):
                return "access_hold"
            db.execute("SAVEPOINT decision")
            try:
                result = self._approve(db, e)
                if hold:
                    self.record(db, e.key, "audit_restored")
                    db.execute("DELETE FROM lab_hold WHERE person=?", (str(e.user),))
                return result
            except AuditUnavailable:
                db.execute("ROLLBACK TO decision")
                # A failed revocation audit must not leave the preceding session usable.
                if e.action in ("retire", "leave", "disable"):
                    db.execute("INSERT OR IGNORE INTO lab_hold VALUES(?,?,?)",
                               (str(e.user), fingerprint(e), self.clock()))
                return "audit_unavailable"
            except (ValueError, sqlite3.IntegrityError):
                db.execute("ROLLBACK TO decision")
                self.record(db, e.key, "approval_conflict")
                return "rejected"

    def _approve(self, db, e):
        old = self.person(db, e.user)
        digest = fingerprint(e)
        # The action belongs to the immutable decision, not to its delivery id.
        # Check under BEGIN IMMEDIATE, including after a newer version is approved.
        prefix = f"{e.company}/{e.request}/{e.revision}/"
        prior = db.execute("SELECT job,digest FROM lab_approvals WHERE job LIKE ?",
                           (prefix + "%",)).fetchall()
        if prior:
            if len(prior) == 1 and prior[0]["job"] == e.key and prior[0]["digest"] == digest:
                return "duplicate"
            raise ValueError("approval revision reused")
        if e.action not in ALLOWED[old["state"] if old else None]:
            raise ValueError("invalid lifecycle transition")
        if old:
            if e.action == "rehire":
                if e.hire_date.isoformat() < old["hire_date"]:
                    raise ValueError("rehire before initial hire")
            elif old["hire_date"] != e.hire_date.isoformat():
                raise ValueError("hire date changes require a verified rehire")
            if (e.version <= old["version"] or old["login"] != e.login
                    or old["employee_no"] != e.employee or old["job"] == e.key):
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
        if old and e.action in ("retire", "leave", "disable"):
            self._supersede_enabled_rehire(db, old, e)
        direct = type(e) is RegisteredHire
        actor = "policy:direct-hire" if direct else str(e.approver)
        db.execute("INSERT INTO lab_approvals VALUES(?,?,?,?,?,?,?)",
                   (e.key, str(e.user), e.version, digest, str(e.proposer), actor, self.clock()))
        db.execute("""INSERT INTO lab_hr VALUES(?,?,?,?,?,?,?,?,?)
          ON CONFLICT(person) DO UPDATE SET manager=excluded.manager, state=excluded.state,
          version=excluded.version, job=excluded.job, digest=excluded.digest, hire_date=excluded.hire_date""",
                   (str(e.user), e.employee, e.login, str(e.manager) if e.manager else None,
                    STATES[e.action], e.version, e.key, digest, e.hire_date.isoformat()))
        db.execute("INSERT INTO lab_payload VALUES(?,?)",
                   (e.key, json.dumps(asdict(e), default=str, sort_keys=True)))
        self.record(db, e.key, "registered_join" if direct else "approved_" + e.action)
        if old:
            self.record(db, e.key, "previous_sessions_invalidated")
        return "accepted"

    def _supersede_enabled_rehire(self, db, old, e):
        """Fence only a proven enable, in the same transaction as the newer revocation."""
        owner = f"{e.company}/{e.user}"
        row = db.execute("""SELECT w.job, m.guid FROM work w
            JOIN identity_map m ON m.owner=w.owner AND m.reserved=1
            JOIN lab_approvals a ON a.job=w.job AND a.digest=w.digest
            WHERE w.job=? AND w.owner=? AND w.digest=? AND w.version=?
              AND a.person=? AND a.version=w.version AND w.pending IS NULL
              AND w.status IN ('retry_wait','leased')
              AND EXISTS (SELECT 1 FROM audit WHERE job=w.job AND event='done_enable')""",
                         (old["job"], owner, old["digest"], old["version"], str(e.user))).fetchone()
        if not row:
            return  # Pending writes and missing proof still follow normal review gates.
        try:
            back = self._load_event(db, row["job"])
        except ValueError:
            return  # Keep access revoked even if the previous snapshot is unreadable.
        if (back.action != "rehire" or back.user != e.user or back.version != old["version"]
                or str(back.verified_guid) != row["guid"]):
            return
        # An earlier retry may already own a lease. Invalidate it before releasing
        # the temporary flag. The GUID and the permanent HR login claim never change.
        db.execute("UPDATE work SET status='superseded',lease=NULL,until=0 WHERE job=?", (back.key,))
        db.execute("UPDATE identity_map SET reserved=0 WHERE owner=? AND guid=?", (owner, row["guid"]))
        self.record(db, back.key, "superseded_after_enable")
        self.record(db, e.key, "prior_rehire_reservation_released")

    def load_event(self, key):
        """Decode an immutable lab approval. Never deserialize code or accept a caller payload."""
        with self.tx() as db:
            return self._load_event(db, key)

    def _load_event(self, db, key):
        row = db.execute("""SELECT a.digest,a.approver,p.body FROM lab_approvals a
            JOIN lab_payload p ON p.job=a.job WHERE a.job=?""", (key,)).fetchone()
        if not row:
            raise ValueError("missing approval")
        try:
            fields = json.loads(row["body"])
            direct = row["approver"] == "policy:direct-hire"
            special = ("manager_guid", "personnel_version") if direct else ("approver", "verified_guid")
            for name in ("company", "user", "request", "proposer", "manager", *special):
                if fields[name] is not None:
                    fields[name] = UUID(fields[name])
            fields["hire_date"] = date.fromisoformat(fields["hire_date"])
            if direct:
                event = RegisteredHire(**fields)
            else:
                fields["extras"] = tuple(fields["extras"])
                event = Event(**fields)
            event.validate(self.company)
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            raise ValueError("malformed approval") from exc
        if event.key != key or fingerprint(event) != row["digest"]:
            raise ValueError("approval digest mismatch")
        return event

    @staticmethod
    def mapping(db, e):
        row = db.execute("SELECT guid FROM identity_map WHERE owner=?",
                         (f"{e.company}/{e.user}",)).fetchone()
        return row[0] if row else None

    def current(self, e):
        with self.tx() as db:
            row = self.person(db, e.user)
            return bool(row and row["digest"] == fingerprint(e) and not self.hold(db, e.user))

    @staticmethod
    def security(db, user):
        row = db.execute("SELECT locked,epoch FROM lab_security WHERE person=?",
                         (str(user),)).fetchone()
        return (bool(row[0]), row[1]) if row else (False, 0)

    def observe_lock(self, user, guid, *, locked, sequence):
        """Trusted ordered observations only. Never unlock AD or update HR from AD."""
        if (type(locked) is not bool or type(sequence) is not int or not 0 < sequence < 2**63
                or not isinstance(user, UUID) or not isinstance(guid, UUID)):
            raise ValueError("invalid lock observation")
        with self.tx() as db:
            owner = f"{self.company.key}/{user}"
            if not db.execute("SELECT 1 FROM identity_map WHERE owner=? AND guid=?",
                              (owner, str(guid))).fetchone():
                raise ValueError("unverified identity")
            prior = db.execute("SELECT * FROM lab_security WHERE person=?", (str(user),)).fetchone()
            if prior and sequence <= prior["sequence"]:
                if sequence == prior["sequence"] and bool(prior["locked"]) != locked:
                    raise ValueError("conflicting observation")
                return "ignored"
            old, epoch = self.security(db, user)
            db.execute("""INSERT INTO lab_security VALUES(?,?,?,?)
                ON CONFLICT(person) DO UPDATE SET sequence=excluded.sequence,
                locked=excluded.locked,epoch=excluded.epoch""",
                       (str(user), sequence, int(locked), epoch + int(locked and not old)))
            if old != locked:
                try:
                    self.record(db, self.person(db, user)["job"],
                                "lock_observed" if locked else "unlock_observed")
                except AuditUnavailable:
                    if locked:
                        return "blocked_audit_unavailable"
                    raise  # roll back the release of the lock
            return "recorded"

    def session_current(self, user, version, *, security_epoch=0):
        """An additional deny gate. Never sufficient to issue a cookie or grant a document."""
        with self.tx() as db:
            locked, epoch = self.security(db, user)
            if locked or type(security_epoch) is not int or epoch != security_epoch:
                return False
            row = db.execute("""SELECT 1 FROM lab_hr h JOIN work w ON h.job=w.job AND h.digest=w.digest
              WHERE h.person=? AND h.version=? AND h.state='active' AND w.status='succeeded'
              AND h.hire_date<=? AND NOT EXISTS (SELECT 1 FROM lab_hold WHERE person=h.person)""",
                             (str(user), version, self.today().isoformat())).fetchone()
            return bool(row)
