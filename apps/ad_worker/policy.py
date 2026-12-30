"""Pure decisions. An authenticated directory principal is never a document ACL."""
from dataclasses import dataclass
from datetime import date
from typing import Literal
from uuid import UUID
import re

DEPARTMENTS = ("HR", "FIN", "LGL", "OPS", "CX", "PLN", "ENG", "INF", "SLS")
ACTIONS = ("join", "change", "disable", "retire", "rehire")
Mode = Literal["local", "ad"]


@dataclass(frozen=True)
class Company:
    key: UUID
    mode: Mode
    suffix: str
    # Mapping is supplied by reviewed configuration, never by a job.
    routes: tuple[tuple[str, UUID, UUID], ...]
    retired: UUID
    pilot: bool = True

    def __post_init__(self):
        if self.mode not in ("local", "ad") or not self.key.int:
            raise ValueError("invalid provider")
        if self.mode == "local":
            return
        if (not self.pilot or not re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+", self.suffix)
                or len(self.suffix) > 253
                or any(len(s) > 63 or s.startswith("-") or s.endswith("-") for s in self.suffix.split("."))):
            raise ValueError("only an isolated, approved directory is supported")
        if sorted(row[0] for row in self.routes) != sorted(DEPARTMENTS):
            raise ValueError("incomplete or duplicate mapping")
        targets = [self.retired] + [target for _, ou, group in self.routes for target in (ou, group)]
        if len(set(targets)) != 19 or not all(g.int for g in targets):
            raise ValueError("ambiguous target")

    def route(self, code):
        if self.mode != "ad":
            raise ValueError("LOCAL cannot use this worker")
        for dept, ou, group in self.routes:
            if dept == code:
                return ou, group
        raise ValueError("unmanaged department")


@dataclass(frozen=True)
class Decision:
    company: UUID
    user: UUID
    request: UUID
    revision: int
    action: str
    login: str
    employee: str
    department: str
    proposer: UUID
    approver: UUID
    approved: bool
    # Must be the aggregate's current HR version; populated by the trusted APP adapter.
    version: int

    def validate(self, company):
        if company.mode != "ad" or self.company != company.key or self.approved is not True:
            raise ValueError("unapproved provider or decision")
        if (self.proposer == self.approver or self.action not in ACTIONS
                or not all(i.int for i in (self.user, self.request, self.proposer, self.approver))
                or any(type(i) is not int or not 0 < i < 2**63 for i in (self.revision, self.version))):
            raise ValueError("invalid approval boundary")
        if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,19}", self.login) or self.login.endswith("."):
            raise ValueError("invalid canonical directory login")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,15}", self.employee):
            raise ValueError("employee identifier requires review")
        company.route(self.department)

    @property
    def key(self):
        return f"{self.company}/{self.request}/{self.revision}/{self.action}"


@dataclass(frozen=True)
class Access:
    company: UUID
    provider: str
    mapped_guid: UUID
    authenticated_guid: UUID
    user_authenticated: bool
    approved: bool
    active: bool
    directory_enabled: bool
    ready: bool
    first_change: bool
    starts: date
    ends: date | None = None


def access_gate(policy: Company, state: Access, today_kst: date) -> str:
    """Caller supplies the server's KST business date. Never create a session here."""
    if (policy.mode != "ad" or state.provider != policy.mode or policy.key != state.company
            or not isinstance(state.mapped_guid, UUID) or not state.mapped_guid.int
            or state.mapped_guid != state.authenticated_guid
            or not all(v is True for v in (state.user_authenticated, state.approved, state.active,
                                           state.directory_enabled, state.ready))
            or not state.starts or today_kst < state.starts
            or (state.ends is not None and today_kst > state.ends)):
        return "deny"
    if state.first_change is not False:
        return "change_only" if state.first_change is True else "deny"
    return "continue_existing_auth_context"
