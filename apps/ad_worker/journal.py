"""Standalone pilot journal. No production schema and no queue payloads or credentials."""
from contextlib import closing, contextmanager
from dataclasses import asdict
import hashlib
import json
import secrets
import sqlite3
import time
from uuid import UUID, uuid4


class Stale(Exception):
    pass


def fingerprint(decision):
    raw = json.dumps(asdict(decision), default=str, sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()


class Journal:
    """Short transactions; every external mutation is fenced by an intent record."""
    def __init__(self, path, clock=time.time):
        self.path, self.clock = path, clock
        with self.tx() as db:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS work(
              job TEXT PRIMARY KEY, owner TEXT NOT NULL, version INTEGER NOT NULL,
              digest TEXT NOT NULL, status TEXT NOT NULL, lease TEXT, until REAL,
              attempts INTEGER NOT NULL DEFAULT 0, pending TEXT, initialized INTEGER DEFAULT 0,
              UNIQUE(owner, version));
            CREATE TABLE IF NOT EXISTS identity_map(
              owner TEXT PRIMARY KEY, guid TEXT NOT NULL UNIQUE, reserved INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS audit(
              sequence INTEGER PRIMARY KEY, job TEXT NOT NULL, at REAL NOT NULL, event TEXT NOT NULL);
            """)

    @contextmanager
    def tx(self):
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            yield db

    def record(self, db, key, event):
        db.execute("INSERT INTO audit(job,at,event) VALUES(?,?,?)", (key, self.clock(), event))

    def claim(self, d):
        key, owner, digest = d.key, f"{d.company}/{d.user}", fingerprint(d)
        with self.tx() as db:
            now = self.clock()
            row = db.execute("SELECT * FROM work WHERE job=?", (key,)).fetchone()
            if row and row["digest"] != digest:
                self.record(db, key, "decision_conflict")
                return "manual_review", None
            last = db.execute("SELECT * FROM work WHERE owner=? ORDER BY version DESC LIMIT 1",
                              (owner,)).fetchone()
            if last and last["version"] > d.version:
                return "superseded", None
            if last and last["version"] == d.version and not row:
                self.record(db, key, "version_conflict")
                return "manual_review", None
            if row and row["status"] not in ("leased", "retry_wait", "awaiting_move"):
                return row["status"], None
            if last and last["status"] == "leased" and last["until"] > now:
                return "busy", None
            if row and row["status"] == "retry_wait" and row["until"] > now:
                return "retry_wait", None
            # Lost lease with a write in flight: never assume rollback.
            if last and last["pending"]:
                db.execute("UPDATE work SET status='manual_review',lease=NULL WHERE job=?", (last["job"],))
                self.record(db, last["job"], "unresolved_intent")
                return "manual_review", None
            if not row:
                db.execute("INSERT INTO work(job,owner,version,digest,status) VALUES(?,?,?,?,'queued')",
                           (key, owner, d.version, digest))
            token = str(uuid4())
            db.execute("UPDATE work SET status='leased',lease=?,until=? WHERE job=?", (token, now+90, key))
            self.record(db, key, "claimed")
            return "leased", token

    def _current(self, db, key, token):
        row = db.execute("SELECT * FROM work WHERE job=? AND status='leased' AND lease=? AND until>?",
                         (key, token, self.clock())).fetchone()
        if not row or db.execute("SELECT 1 FROM work WHERE owner=? AND version>?",
                                 (row["owner"], row["version"])).fetchone():
            raise Stale
        return row

    def snapshot(self, key, token):
        with self.tx() as db:
            work = self._current(db, key, token)
            mapping = db.execute("SELECT * FROM identity_map WHERE owner=?", (work["owner"],)).fetchone()
            return (UUID(mapping["guid"]) if mapping else None,
                    bool(mapping and mapping["reserved"]), bool(work["initialized"]))

    def completed(self, key, token, step):
        with self.tx() as db:
            self._current(db, key, token)
            return bool(db.execute("SELECT 1 FROM audit WHERE job=? AND event=?",
                                   (key, "done_" + step)).fetchone())

    def intent(self, key, token, step):
        with self.tx() as db:
            item = self._current(db, key, token)
            if item["pending"]:
                raise Stale
            db.execute("UPDATE work SET pending=? WHERE job=?", (step, key))
            self.record(db, key, "start_" + step)

    def complete(self, key, token, step, guid=None):
        with self.tx() as db:
            item = self._current(db, key, token)
            if item["pending"] != step:
                raise Stale
            if step in ("create_disabled", "link_disabled"):
                if not isinstance(guid, UUID) or not guid.int:
                    raise ValueError("invalid creation receipt")
                db.execute("INSERT INTO identity_map(owner,guid) VALUES(?,?)", (item["owner"], str(guid)))
            if step == "require_change":
                db.execute("UPDATE work SET initialized=1 WHERE job=?", (key,))
            db.execute("UPDATE work SET pending=NULL WHERE job=?", (key,))
            self.record(db, key, "done_" + step)

    def finish(self, key, token, status, *, reserve=None):
        with self.tx() as db:
            row = self._current(db, key, token)
            until, count = 0, row["attempts"]
            if row["pending"]:
                status = "manual_review"
            if status == "retry_wait":
                if count >= 3:
                    status = "manual_review"
                else:
                    until = self.clock() + (30, 120, 600)[count] + secrets.randbelow(10)
                    count += 1
            if reserve is not None and status in ("succeeded", "awaiting_move"):
                db.execute("UPDATE identity_map SET reserved=? WHERE owner=?", (int(reserve), row["owner"]))
            db.execute("UPDATE work SET status=?,attempts=?,until=?,lease=NULL WHERE job=?",
                       (status, count, until, key))
            self.record(db, key, status)
            return status
