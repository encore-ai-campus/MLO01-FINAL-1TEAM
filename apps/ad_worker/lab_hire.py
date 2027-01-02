"""DB-confirmed ordinary hires for the isolated directory. No human approval surrogate."""
from dataclasses import dataclass
from datetime import date
import re
from uuid import UUID

from .lab_policy import Event, hiring_groups, installation, role_group


@dataclass(frozen=True)
class RegisteredHire:
    """Server snapshot only. No client-supplied permissions, DN, group or credentials."""

    company: UUID
    request: UUID
    revision: int
    user: UUID
    proposer: UUID
    employee: str
    login: str
    first_name: str
    last_name: str
    display_name: str
    department: str
    position: str
    title: str
    role: str
    manager: UUID
    manager_guid: UUID
    org_version: str
    hire_date: date
    personnel_version: UUID

    action = "join"
    version = 1

    @property
    def key(self):
        return f"{self.company}/{self.request}/{self.revision}/join"

    def validate(self, company):
        from .login_id import candidates

        if (self.company != company.key or company != installation(company.key)
                or any(not isinstance(v, UUID) or not v.int for v in
                       (self.user, self.request, self.manager, self.manager_guid, self.proposer,
                        self.personnel_version))
                or self.user in (self.manager, self.proposer)
                or type(self.revision) is not int or not 0 < self.revision < 2**63
                or type(self.org_version) is not str or not 0 < len(self.org_version) <= 256
                or not self.org_version.isprintable() or self.org_version.strip() != self.org_version
                or type(self.hire_date) is not date
                or role_group(company, self.role) not in hiring_groups(company).ordinary
                or not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", self.employee)
                or any(not re.fullmatch(r"[가-힣A-Za-z0-9 .()_-]{1,40}", s)
                       for s in (self.position, self.title))
                or any(type(s) is not str or not s or s.strip() != s or len(s) > 64
                       or not s.isprintable() for s in (self.display_name, self.position, self.title))
                or self.login not in candidates(self.last_name, self.first_name)):
            raise ValueError("invalid committed ordinary hire")
        company.route(self.department)

    def target(self, company):
        self.validate(company)
        ou, group = company.route(self.department)
        return ou, frozenset((group, role_group(company, self.role)))

    @property
    def attributes(self):
        # Fixture CNs are GUIDs under the synthetic primary OU. Never derive a live DN.
        return (("employeeID", self.employee), ("givenName", self.first_name),
                ("sn", self.last_name), ("displayName", self.display_name),
                ("sAMAccountName", self.login), ("userPrincipalName", self.login + "@fixture.invalid"),
                ("department", self.department), ("title", self.title),
                ("manager", f"CN={self.manager_guid},OU={self.department},OU=Users,DC=fixture,DC=invalid"))


def check_leader(roster, db, hire):
    """Require one current head and a proven DB UUID to directory GUID link."""
    row = roster.person(db, hire.manager)
    if (not row or row["state"] != "active" or row["hire_date"] > roster.today().isoformat()
            or roster.security(db, hire.manager)[0]):
        raise ValueError("unavailable department head")
    roster.check_manager(db, hire)
    leader = roster._load_event(db, row["job"])
    if (type(leader) is not Event or leader.user != hire.manager
            or leader.department != hire.department
            or role_group(roster.company, leader.role) != hiring_groups(roster.company).head
            or roster.mapping(db, leader) != str(hire.manager_guid)
            or not db.execute("SELECT 1 FROM work WHERE job=? AND digest=? AND status='succeeded'",
                              (row["job"], row["digest"])).fetchone()):
        raise ValueError("department head mapping mismatch")
    # Count designated heads, including those whose AD synchronization is still pending.
    count = db.execute("""SELECT count(*) FROM lab_hr h JOIN lab_payload p ON h.job=p.job
        WHERE h.state='active' AND json_extract(p.body,'$.role')=?
        AND json_extract(p.body,'$.department')=?""", (leader.role, hire.department)).fetchone()[0]
    if count != 1:
        raise ValueError("ambiguous department head")
    return leader
