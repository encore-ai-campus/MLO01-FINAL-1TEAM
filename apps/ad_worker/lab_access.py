"""Login team's offline contract candidate. No password, cookie, UI or HTTP implementation."""
from dataclasses import dataclass, replace
from datetime import date
from uuid import UUID

from .lab_worker import LabWorker
from .policy import Access, access_gate
from .worker import Review


@dataclass(frozen=True)
class Outcome:
    status: int
    gate: str
    security_epoch: int | None = None


def evaluate(worker: LabWorker, event, state: Access, result: str, today: date) -> Outcome:
    """Evaluate trusted adapter observations. No LDAP group is a document entitlement."""
    if state.provider != "ad" or state.company != worker.policy.key:
        return Outcome(403, "deny")
    if result in {"network", "tls", "crl", "vpn", "dns", "timeout"}:
        return Outcome(503, "unavailable")
    if result != "authenticated" or state.user_authenticated is not True:
        return Outcome(401, "deny")
    if today < event.hire_date:
        return Outcome(403, "deny")
    roster = worker.journal
    with roster.tx() as db:
        linked = roster.mapping(db, event)
        locked, epoch = roster.security(db, event.user)
    if locked:
        return Outcome(401, "deny")
    if not linked or state.mapped_guid != UUID(linked):
        return Outcome(403, "deny")
    try:
        if worker.inspect(event):
            return Outcome(403, "deny")
        account = worker.directory.read(UUID(linked))
    except ConnectionError:
        return Outcome(503, "unavailable")
    except Review:
        return Outcome(403, "deny")
    if not roster.session_current(event.user, event.version, security_epoch=epoch):
        return Outcome(403, "deny")
    if account.must_change:
        state = replace(state, first_change=True)
    gate = access_gate(worker.policy, state, today)
    if gate == "continue_existing_auth_context":
        return Outcome(200, gate, epoch)
    return Outcome(403, gate)
