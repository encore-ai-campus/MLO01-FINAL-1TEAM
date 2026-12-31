"""Internal AD inbox for committed ordinary hires. Synthetic DB and directory only."""
from dataclasses import dataclass
import sqlite3
from uuid import UUID

from .app_contract import Reply
from .lab_hire import RegisteredHire, check_leader
from .lab_roster import AuditUnavailable, Roster
from .lab_worker import LabWorker
from .worker import Review


# APP-side projection for the isolated direct-hire proposal. No account secrets.
# The APP holds the HR lock and compares current authority through DepartmentScope.
HIRE_SQL = """
SELECT p.company, h.request_id AS request, h.revision, p.recipient AS "user",
       h.registered_by AS proposer, p.employee, p.login, h.first_name, h.last_name,
       p.name AS display_name, p.department, p.position, h.job_title AS title,
       p.role, p.manager, h.organization_version AS org_version,
       p.hire_date, h.personnel_version
  FROM upmutok_accounts.hire h
  JOIN upmutok_accounts.current_personnel p ON p.recipient=h.recipient
  JOIN public.user_account u ON u.user_id=p.recipient
 WHERE p.company=$1 AND h.request_id=$2 AND h.revision=$3
   AND h.provider='ad' AND u.auth_provider='ad' AND p.active AND u.status='pending'
   AND h.ad_result IN ('queued','accepted') AND p.version=h.personnel_version
   AND p.role IN ('employee','new_hire') AND u.role=p.role
   AND u.login_id=p.login AND u.employee_no=p.employee AND u.dept_code=p.department
   AND u.name=p.name AND p.manager IS NOT NULL
   AND NOT EXISTS (SELECT FROM upmutok_accounts.account_lock l WHERE l.user_id=u.user_id)
 FOR SHARE OF h,p,u
"""


@dataclass(frozen=True)
class DepartmentScope:
    """Trusted authorization result for the registering head or their verified delegate."""

    company: UUID
    department: str
    actor: UUID
    manager: UUID
    org_version: str


def accept_hire(roster, mode, notice, read_registered):
    """Read the server-owned HR record and current scope under the same write lock.

    The APP owns authentication, authority, the unique login reservation and HR/IT
    notifications. The outbox carries only a stable request UUID and revision.
    A rehire or additional assignment must use its own reviewed workflow.
    """
    if mode != "ad" or type(roster) is not Roster:
        return Reply(403, "AD_DISABLED")
    if type(notice) is not dict or set(notice) != {"request_id", "revision"}:
        return Reply(400, "INVALID_INPUT")
    raw, revision = notice["request_id"], notice["revision"]
    if type(raw) is not str or type(revision) is not int or not 0 < revision < 2**63:
        return Reply(400, "INVALID_INPUT")
    try:
        request = UUID(raw)
    except ValueError:
        return Reply(400, "INVALID_INPUT")
    if not request.int or str(request) != raw:
        return Reply(400, "INVALID_INPUT")
    try:
        with roster.tx() as db:
            company = roster.company
            hire, scope = read_registered(db, company.key, request, revision)
            if (type(hire) is not RegisteredHire or type(scope) is not DepartmentScope
                    or (hire.company, hire.request, hire.revision) != (company.key, request, revision)
                    or scope.company != company.key or scope.actor != hire.proposer
                    or scope.department != hire.department):
                return Reply(403, "REGISTRATION_REQUIRED")
            hire.validate(company)
            if (scope.org_version != hire.org_version
                    or scope.manager != hire.manager or roster.hold(db, hire.user)):
                return Reply(409, "HR_CONFLICT")
            check_leader(roster, db, hire)
            result = roster._approve(db, hire)
    except AuditUnavailable:
        return Reply(503, "AUDIT_UNAVAILABLE")
    except (ValueError, AttributeError, TypeError, sqlite3.IntegrityError):
        return Reply(409, "HR_CONFLICT")
    except (OSError, sqlite3.DatabaseError):
        return Reply(503, "HR_UNAVAILABLE")
    if result == "duplicate":
        return Reply(200, "already_accepted", hire.key)
    return Reply(202, "accepted", hire.key)


@dataclass(frozen=True)
class HireResult:
    """Machine-facing result only. APP must correlate job and user before updating status."""

    job: str
    status: str
    user_id: UUID | None = None
    object_guid: UUID | None = None
    personnel_version: UUID | None = None


def run_hire(worker: LabWorker, job: str) -> HireResult:
    """Only a direct hire can enter this adapter. Do not run arbitrary queued decisions."""
    if type(worker) is not LabWorker or type(job) is not str:
        raise TypeError("isolated hire worker required")
    roster = worker.journal
    try:
        hire = roster.load_event(job)
        if type(hire) is not RegisteredHire:
            return HireResult(job, "invalid_registration")
        result = worker.process(hire)
        if result != "succeeded":
            return HireResult(job, result, hire.user)
        # An earlier successful receipt cannot attest to a later directory observation.
        if worker.inspect(hire):
            return HireResult(job, "manual_review", hire.user)
        with roster.tx() as db:
            if roster.person(db, hire.user)["job"] != job or roster.hold(db, hire.user):
                return HireResult(job, "not_current", hire.user)
            mapped = roster.mapping(db, hire)
            if not mapped:
                return HireResult(job, "manual_review", hire.user)
            return HireResult(job, result, hire.user, UUID(mapped), hire.personnel_version)
    except (Review, ValueError):
        return HireResult(job, "manual_review")
    except (OSError, sqlite3.DatabaseError):
        return HireResult(job, "unavailable")
