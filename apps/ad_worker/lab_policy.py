"""Reviewed, synthetic HR input. No DN, privilege flag or provider comes from the browser."""
from dataclasses import dataclass, replace
from datetime import date
import re
from uuid import UUID, uuid5

from .policy import Company, Decision, DEPARTMENTS

# Only fixture identifiers. Actual AD targets must be discovered and reviewed by GUID.
ROLES = ("employee", "dept_manager")
POSITIONS = ("P1", "P2", "P3")
STATES = {"join": "active", "change": "active", "leave": "leave",
          "disable": "disabled", "retire": "retired", "resume": "active", "rehire": "active"}
ALLOWED = {
    None: {"join"},
    "active": {"change", "leave", "disable", "retire"},
    "disabled": {"resume", "retire"},
    "leave": {"resume", "disable", "retire"},
    "retired": {"rehire"},
}


def installation(key: UUID) -> Company:
    routes = tuple((code, uuid5(key, "Users/" + code), uuid5(key, "DepartmentGroups/" + code))
                   for code in DEPARTMENTS)
    return Company(key, "ad", "fixture.invalid", routes, uuid5(key, "Retired"))


def role_routes(company: Company) -> dict[str, UUID]:
    """Fixture inventory only. Resolve HR assignments, never authorize a caller."""
    if company != installation(company.key):
        raise ValueError("unknown fixture company")
    # Synthetic onboarding only. Do not silently expand the pilot manifest.
    return {name: uuid5(company.key, "RoleGroups/" + name) for name in (*ROLES, "new_hire")}


def role_group(company: Company, role: str) -> UUID:
    try:
        return role_routes(company)[role]
    except (KeyError, TypeError):
        raise ValueError("unapproved application role") from None


@dataclass(frozen=True)
class HiringGroups:
    ordinary: frozenset[UUID]
    head: UUID


def hiring_groups(company: Company) -> HiringGroups:
    """Fixture placement policy by installation. Caller authorization stays in APP."""
    routes = role_routes(company)
    if len(set(routes.values())) != len(routes):
        raise ValueError("ambiguous hiring groups")
    return HiringGroups(frozenset((routes["employee"], routes["new_hire"])), routes["dept_manager"])


@dataclass(frozen=True)
class Event(Decision):
    first_name: str
    last_name: str
    position: str
    role: str
    manager: UUID | None
    hire_date: date
    extras: tuple[str, ...] = ()
    # Record from the separate identity verification step, never an asserted email or name.
    verified_guid: UUID | None = None

    def validate(self, company):
        if type(self.hire_date) is not date:
            raise ValueError("HR hire date required")
        if self.action not in STATES or company != installation(company.key):
            raise ValueError("unsupported event or mismatched sandbox inventory")
        verb = {"leave": "disable", "resume": "change"}.get(self.action, self.action)
        Decision.validate(replace(self, action=verb), company)
        if any(not isinstance(v, str) or not re.fullmatch(r"[A-Za-z]+(?:[- '][A-Za-z]+)*", v)
               or len(v) > 64 for v in (self.first_name, self.last_name)):
            raise ValueError("missing or invalid English name")
        if self.position not in POSITIONS:
            raise ValueError("unmanaged position")
        role_group(company, self.role)
        if (type(self.extras) is not tuple or len(self.extras) != len(set(self.extras))
                or self.department in self.extras or not set(self.extras) <= set(DEPARTMENTS)):
            raise ValueError("invalid additional department")
        if self.manager is not None and (not isinstance(self.manager, UUID)
                                         or not self.manager.int or self.manager == self.user):
            raise ValueError("invalid reporting line")
        if (self.action == "rehire") != (self.verified_guid is not None):
            raise ValueError("unexpected or missing rehire identity evidence")

    def target(self, company):
        self.validate(company)
        ou, _ = company.route(self.department)
        if self.action == "retire":
            ou = company.retired
        groups = set()
        if STATES[self.action] == "active":
            groups = {company.route(code)[1] for code in (self.department, *self.extras)}
            groups.add(role_group(company, self.role))
        return ou, frozenset(groups)

    @property
    def attributes(self):
        return self.first_name, self.last_name, self.position, self.department, self.manager


def managed(company):
    return {g for _, _, g in company.routes} | set(role_routes(company).values())
