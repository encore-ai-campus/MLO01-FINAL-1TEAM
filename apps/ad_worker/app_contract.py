"""Internal APP handoff candidate. No routes, secrets, DB connection factory or live LDAP."""
from dataclasses import dataclass
from uuid import UUID

from .lab_access import Outcome
from .lab_policy import Event
from .lab_roster import AuditUnavailable, Roster


@dataclass(frozen=True)
class Reply:
    status: int
    code: str
    job: str | None = None


def login_response(mode, result: Outcome | None):
    """Only after the trusted access gate. A successful result still needs a session commit."""
    if mode == "local":
        return Reply(0, "existing_local_handler")
    if mode != "ad" or type(result) is not Outcome:
        return Reply(503, "AUTH_UNAVAILABLE")
    if (result.status == 200 and result.gate == "continue_existing_auth_context"
            and type(result.security_epoch) is int and result.security_epoch >= 0):
        return Reply(200, "session_commit_required")
    if result.status == 401:
        return Reply(401, "INVALID_CREDENTIALS")
    if result.status == 403:
        return Reply(403, "ACCOUNT_UNAVAILABLE")
    return Reply(503, "AUTH_UNAVAILABLE")


def accept_notice(roster: Roster, mode, notice, read_approved):
    """Isolated APP inbox. Only the authenticated server resolves the DB snapshot.

    One stable request id and revision identify one approved event, even if the
    action or user changes. The existing ledger supplies atomic intent and audit.
    """
    if mode != "ad" or type(roster) is not Roster:
        return Reply(403, "AD_DISABLED")
    if type(notice) is not dict or set(notice) != {"request_id", "revision"}:
        return Reply(400, "INVALID_INPUT")
    raw, revision = notice["request_id"], notice["revision"]
    if not isinstance(raw, str) or type(revision) is not int or not 0 < revision < 2**63:
        return Reply(400, "INVALID_INPUT")
    try:
        request = UUID(raw)
    except ValueError:
        return Reply(400, "INVALID_INPUT")
    if not request.int or str(request) != raw:
        return Reply(400, "INVALID_INPUT")
    try:
        e = read_approved(roster.company.key, request, revision)
    except (ConnectionError, TimeoutError):
        return Reply(503, "HR_UNAVAILABLE")
    if (type(e) is not Event or e.company != roster.company.key or e.request != request
            or e.revision != revision or e.approved is not True):
        return Reply(403, "APPROVAL_REQUIRED")
    try:
        e.validate(roster.company)
    except (ValueError, TypeError, AttributeError):
        return Reply(409, "HR_CONFLICT")
    try:
        result = roster.approve(e)
    except AuditUnavailable:
        return Reply(503, "AUDIT_UNAVAILABLE")
    if result == "accepted":
        return Reply(202, result, e.key)
    if result == "duplicate":
        return Reply(200, "already_accepted", e.key)
    if result == "audit_unavailable":
        return Reply(503, "AUDIT_UNAVAILABLE")
    return Reply(409, "HR_CONFLICT")


# APP login service boundary only. The Worker never gets a session DB role.
LOCK_USER = "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))"
IS_AD = "SELECT auth_provider = 'ad' FROM public.user_account WHERE user_id = $1"
REVOKE = """
UPDATE upmutok_auth.session AS s
   SET token_hash = NULL,
       revoked_at = CASE WHEN expires_at > statement_timestamp()
                         THEN statement_timestamp() ELSE revoked_at END
 WHERE s.user_id = $1 AND s.revoked_at IS NULL AND s.token_hash IS NOT NULL
   AND EXISTS (SELECT 1 FROM public.user_account AS a
                WHERE a.user_id = s.user_id AND a.auth_provider = 'ad')
"""


async def revoke_in_hr_transaction(conn, company, event, claim_current, audit):
    """APP-owned transaction, single-company install. Propagate every error to abort.

    Under the same login lock, the trusted DB adapter must fence the account
    against re-login, validate the latest approved version and claim once.
    """
    if (type(event) is not Event or company.mode != "ad" or event.company != company.key
            or event.approved is not True or not conn.is_in_transaction()):
        raise ValueError("AD approval transaction required")
    event.validate(company)
    await conn.execute(LOCK_USER, f"upmutok-login-user:{event.user}")
    if await conn.fetchval(IS_AD, event.user) is not True:
        raise ValueError("not an AD account")
    if await claim_current(conn, event) is not True:
        raise ValueError("unverified, stale or replayed HR transition")
    changed = await conn.execute(REVOKE, event.user)
    if changed not in {"UPDATE 0", "UPDATE 1"}:
        raise ValueError("unexpected session cardinality")
    if await audit(conn, event.key, changed == "UPDATE 1") is not True:
        raise AuditUnavailable("session audit unavailable")
    return changed == "UPDATE 1"
