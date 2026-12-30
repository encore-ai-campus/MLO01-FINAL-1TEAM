"""Synthetic HR decisions only. Queue storage is separate from the side-effect journal."""
from contextlib import contextmanager, closing
import sqlite3
from uuid import UUID, uuid4

from .journal import fingerprint
from .policy import Decision

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS pilot_person(
        company TEXT NOT NULL, person TEXT NOT NULL, login TEXT NOT NULL, employee TEXT NOT NULL,
        PRIMARY KEY(company,person), UNIQUE(company,login), UNIQUE(company,employee))""",
    """CREATE TABLE IF NOT EXISTS pilot_decision(
        job TEXT PRIMARY KEY, company TEXT NOT NULL, person TEXT NOT NULL, request TEXT NOT NULL,
        revision BIGINT NOT NULL CHECK(revision>0), version BIGINT NOT NULL CHECK(version>0),
        action TEXT NOT NULL CHECK(action IN ('join','change','retire','rehire','disable')),
        dept TEXT NOT NULL, proposer TEXT NOT NULL, approver TEXT NOT NULL CHECK(approver<>proposer),
        digest TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'queued'
            CHECK(state IN ('queued','running','retry_wait','awaiting_move','succeeded',
                            'manual_review','superseded','revoked')),
        lease TEXT, due DOUBLE PRECISION NOT NULL DEFAULT 0, UNIQUE(company,person,version),
        FOREIGN KEY(company,person) REFERENCES pilot_person(company,person))""",
    "CREATE INDEX IF NOT EXISTS pilot_ready ON pilot_decision(state,due,job)",
    """CREATE TABLE IF NOT EXISTS pilot_event(
        job TEXT NOT NULL REFERENCES pilot_decision(job), event TEXT NOT NULL,
        at_time DOUBLE PRECISION NOT NULL)""",
)


class Queue:
    """One reviewed, isolated DB per pilot. The PostgreSQL factory must use a dedicated schema."""
    def __init__(self, company, journal, pg_factory=None):
        if company.mode != "ad" or company.pilot is not True:
            raise ValueError("pilot AD only")
        self.company = company
        self.journal = journal
        self.pg = pg_factory

    @contextmanager
    def transaction(self):
        factory = self.pg or (lambda: sqlite3.connect(self.journal.path, timeout=5))
        with closing(factory()) as c, c:
            if self.pg:
                if c.execute("SELECT current_schema(),inet_server_addr()").fetchone() != ("ad_pilot", None):
                    raise ValueError("isolated local schema required")
            else:
                c.execute("PRAGMA foreign_keys=ON")
                c.execute("BEGIN IMMEDIATE")

            def query(sql, values=()):
                return c.execute(sql.replace("?", "%s") if self.pg else sql, values)
            yield query

    def initialize(self):
        with self.transaction() as q:
            for statement in SCHEMA:
                q(statement)

    def _event(self, q, job, name):
        q("INSERT INTO pilot_event VALUES(?,?,?)", (job, name, self.journal.clock()))

    def enqueue(self, d):
        """Only the trusted synthetic approval producer calls this method."""
        if type(d) is not Decision:
            raise ValueError("extended approvals require their own versioned store")
        d.validate(self.company)
        c, u = str(d.company), str(d.user)
        with self.transaction() as q:
            q("""INSERT INTO pilot_person VALUES(?,?,?,?)
                 ON CONFLICT(company,person) DO NOTHING""", (c, u, d.login, d.employee))
            person = q("SELECT login,employee FROM pilot_person WHERE company=? AND person=?" +
                       (" FOR UPDATE" if self.pg else ""), (c, u)).fetchone()
            if person != (d.login, d.employee):
                raise ValueError("identity drift")
            inserted = q("""INSERT INTO pilot_decision
                (job,company,person,request,revision,version,action,dept,proposer,approver,digest)
                VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(job) DO NOTHING""",
                         (d.key, c, u, str(d.request), d.revision, d.version, d.action,
                          d.department, str(d.proposer), str(d.approver), fingerprint(d))).rowcount
            if not inserted:
                if q("SELECT digest FROM pilot_decision WHERE job=?", (d.key,)).fetchone()[0] != fingerprint(d):
                    raise ValueError("immutable approval")
                return False
            if q("SELECT 1 FROM pilot_decision WHERE company=? AND person=? AND version>?",
                 (c, u, d.version)).fetchone():
                raise ValueError("stale decision")
            q("""UPDATE pilot_decision SET state='superseded',lease=NULL
                 WHERE company=? AND person=? AND version<? AND state IN
                 ('queued','running','retry_wait','awaiting_move')""", (c, u, d.version))
            self._event(q, d.key, "queued")
            return True

    def revoke(self, key):
        with self.transaction() as q:
            if q("""UPDATE pilot_decision SET state='revoked',lease=NULL
                    WHERE job=? AND company=? AND state IN ('queued','running','retry_wait','awaiting_move')""",
                 (key, str(self.company.key))).rowcount:
                self._event(q, key, "revoked")

    def current(self, decision, token):
        with self.transaction() as q:
            return bool(q("""SELECT 1 FROM pilot_decision WHERE job=? AND digest=? AND state='running'
                             AND lease=? AND due>? AND company=?""",
                          (decision.key, fingerprint(decision), token, self.journal.clock(),
                           str(self.company.key))).fetchone())

    def claim(self, key, *, expected=None):
        now, token = self.journal.clock(), str(uuid4())
        with self.transaction() as q:
            if not q("""UPDATE pilot_decision SET state='running',lease=?,due=?
                        WHERE job=? AND company=? AND state IN ('queued','running','retry_wait','awaiting_move')
                        AND due<=?""", (token, now+120, key, str(self.company.key), now)).rowcount:
                return None
            row = q("""SELECT d.company,d.person,d.request,d.revision,d.action,p.login,p.employee,
                              d.dept,d.proposer,d.approver,d.version,d.digest FROM pilot_decision d
                       JOIN pilot_person p ON d.company=p.company AND d.person=p.person WHERE d.job=?""",
                    (key,)).fetchone()
            d = Decision(UUID(row[0]), UUID(row[1]), UUID(row[2]), *row[3:8],
                         UUID(row[8]), UUID(row[9]), True, row[10])
            if d.key != key or fingerprint(d) != row[11]:
                raise ValueError("source mismatch")
            if expected is not None and (type(expected) is not Decision or d != expected):
                raise ValueError("single-target decision changed")
            d.validate(self.company)
            self._event(q, key, "running")
            return d, token

    def run(self, key, directory, *, expected=None):
        from .worker import Worker
        claimed = self.claim(key, expected=expected)
        if not claimed:
            return "not_claimed"
        decision, token = claimed
        worker = Worker(self.company, directory, self.journal,
                        guard=lambda d: self.current(d, token))
        status = worker.process(decision)
        due = 0
        if status in ("busy", "lease_lost", "retry_wait"):
            status = "retry_wait"
            with self.journal.tx() as db:
                row = db.execute("SELECT until FROM work WHERE job=?", (key,)).fetchone()
                due = max(self.journal.clock()+1, (row[0] if row else None) or 0)
        with self.transaction() as q:
            if not q("""UPDATE pilot_decision SET state=?,lease=NULL,due=?
                        WHERE job=? AND state='running' AND lease=? AND due>?""",
                     (status, due, key, token, self.journal.clock())).rowcount:
                return "lease_lost"
            self._event(q, key, status)
        return status
