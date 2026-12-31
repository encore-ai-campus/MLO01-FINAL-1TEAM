"""Offline bridge for APP's committed-hire dispatcher. No LDAP client or session writer."""
from dataclasses import fields
import sqlite3
from uuid import UUID

from .app_contract import Reply
from .journal import fingerprint
from .lab_hire import RegisteredHire
from .lab_worker import LabWorker
from .onboarding import DepartmentScope, HireResult, accept_hire
from .worker import Review


_COLUMNS = ({f.name for f in fields(RegisteredHire)} - {"manager_guid"}) | {"ad_result"}


class LabDispatch:
    """Consume only the server-side row after APP has locked and rechecked the head.

    The job runner is independent. In particular, reading a result during an APP
    transaction must never issue a directory write or advance a lease.
    """

    def __init__(self, worker: LabWorker):
        if type(worker) is not LabWorker:
            raise TypeError("isolated directory required")
        self.worker = worker

    async def accept(self, notice, snapshot):
        if (type(snapshot) is not dict or set(snapshot) != _COLUMNS
                or snapshot["ad_result"] not in ("queued", "accepted", "failed")
                or snapshot["proposer"] != snapshot["manager"]):
            return Reply(403, "REGISTRATION_REQUIRED")
        roster = self.worker.journal
        data = snapshot.copy()
        del data["ad_result"]

        def read(db, company, request, revision):
            if (data["company"], data["request"], data["revision"]) != (company, request, revision):
                raise ValueError("mismatched notice")
            leader_id = data["manager"]
            if not isinstance(leader_id, UUID) or not leader_id.int:
                raise ValueError("missing manager")
            row = db.execute("SELECT guid FROM identity_map WHERE owner=? AND reserved=0",
                             (f"{company}/{leader_id}",)).fetchone()
            if not row:
                raise ValueError("unresolved manager")
            hire = RegisteredHire(**data, manager_guid=UUID(row["guid"]))
            return hire, DepartmentScope(company, hire.department, hire.proposer,
                                         leader_id, hire.org_version)

        return accept_hire(roster, roster.company.mode, notice, read)

    async def inspect(self, job):
        roster = self.worker.journal
        try:
            hire = roster.load_event(job)
            if type(hire) is not RegisteredHire:
                raise ValueError("not a registration")
            with roster.tx() as db:
                person = roster.person(db, hire.user)
                digest = fingerprint(hire)
                if (not person or person["job"] != job or person["digest"] != digest
                        or roster.hold(db, hire.user)):
                    return HireResult(job, "not_current", hire.user)
                work = db.execute("SELECT * FROM work WHERE job=?", (job,)).fetchone()
                if not work:
                    return None
                if (work["owner"] != f"{hire.company}/{hire.user}" or work["digest"] != digest
                        or work["version"] != hire.version):
                    return HireResult(job, "manual_review", hire.user)
                status = work["status"]
                if status == "leased":
                    return HireResult(job, "busy", hire.user)
                if status != "succeeded":
                    return HireResult(job, status, hire.user)
                proof = db.execute("""SELECT count(DISTINCT event) FROM audit WHERE job=?
                    AND event IN ('done_create_disabled','done_require_change','done_enable','succeeded')
                    """, (job,)).fetchone()[0]
                if work["pending"] or not work["initialized"] or proof != 4:
                    return HireResult(job, "manual_review", hire.user)
                self.worker._check_hire(db, hire)
                mapped = roster.mapping(db, hire)
            if not mapped or self.worker.inspect(hire):
                return HireResult(job, "manual_review", hire.user)
            # The directory observation cannot share a transaction with the APP.
            with roster.tx() as db:
                latest = roster.person(db, hire.user)
                if (not latest or latest["job"] != job or latest["digest"] != digest
                        or roster.mapping(db, hire) != mapped or roster.hold(db, hire.user)):
                    return HireResult(job, "not_current", hire.user)
                if roster.security(db, hire.user)[0]:
                    return HireResult(job, "waiting_unlock", hire.user)
                self.worker._check_hire(db, hire)
            return HireResult(job, status, hire.user, UUID(mapped), hire.personnel_version)
        except Review:
            return HireResult(job, "manual_review", hire.user)
        except (sqlite3.DatabaseError, ValueError) as exc:
            raise OSError("registration receipt unavailable") from exc
