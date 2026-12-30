"""In-memory HR contract for one disposable company. No production policy defaults."""
from dataclasses import dataclass
import re
from uuid import UUID

from candidate import Refused


@dataclass(frozen=True, repr=False)
class Profile:
    reference: UUID  # immutable snapshot version, not the account UUID
    recipient: UUID
    company: UUID
    department: str
    position: str
    employee_no: str
    login_id: str
    name: str


@dataclass(frozen=True, repr=False)
class Directory:
    company: UUID
    positions: frozenset[tuple[str, str]]
    roster: tuple[Profile, ...]

    def resolve(self, decision):
        if not isinstance(self.company, UUID) or not self.company.int:
            raise Refused("Missing company")
        for dept, position in self.positions:
            for code in (dept, position):
                if not isinstance(code, str) or not code or code.strip() != code or not code.isprintable():
                    raise Refused("Invalid assignment reference")
        refs, recipients, numbers, logins = set(), set(), set(), set()
        selected = None
        for row in self.roster:
            if (not isinstance(row, Profile) or row.company != self.company
                    or (row.department, row.position) not in self.positions
                    or not all(isinstance(key, UUID) and key.int for key in (row.recipient, row.reference))
                    or not isinstance(row.login_id, str) or not re.fullmatch(r"[a-z0-9._-]{1,64}", row.login_id)
                    or not isinstance(row.employee_no, str) or not isinstance(row.name, str)
                    or not 1 <= len(row.employee_no) <= 50 or not 1 <= len(row.name) <= 64
                    or any(v != v.strip() or not v.isprintable() for v in (row.employee_no, row.name))):
                raise Refused("Invalid personnel snapshot")
            for key, seen in ((row.reference, refs), (row.recipient, recipients),
                              (row.employee_no, numbers), (row.login_id, logins)):
                if key in seen:
                    raise Refused("Duplicate personnel entry")
                seen.add(key)
            if row.reference == decision.profile_ref:
                selected = row
        if (selected is None or selected.recipient != decision.recipient
                or selected.department != decision.department or decision.role != "admin"):
            raise Refused("Profile does not match approval")
        return selected


@dataclass(frozen=True, repr=False)
class ReviewPacket:
    # Supplied by an independent trusted approval adapter, never by form fields.
    approval: UUID
    snapshot: Profile
    designation: UUID
    identity_policy: UUID
    delivery_policy: UUID
    recovery_policy: UUID


def require_review(authority, reference, profile):
    """Resolve current policy from the trusted adapter, never from a client."""
    try:
        packet = authority.reviewed_packet(reference)
        if (not isinstance(packet, ReviewPacket) or packet.approval != reference
                or packet.snapshot != profile
                or not all(isinstance(k, UUID) and k.int for k in (
                    packet.designation, packet.identity_policy, packet.delivery_policy,
                    packet.recovery_policy))):
            raise Refused()
    except Exception:
        raise Refused("Incomplete or stale policy and personnel review") from None
    return packet


async def bind_profile(conn, uid, profile, *, reserve=False):
    """Called under the existing account table lock. One company per isolated DB."""
    if not conn.is_in_transaction():
        raise Refused("Enrollment transaction required")
    if await conn.fetchval("""
        SELECT EXISTS (SELECT FROM public.user_account WHERE user_id<>$1
            AND (employee_no=$2 OR login_id=$3))
    """, uid, profile.employee_no, profile.login_id):
        raise Refused("Account conflict")
    if reserve:
        await conn.execute("""
            UPDATE public.user_account SET employee_no=$2,login_id=$3,name=$4,email=NULL
            WHERE user_id=$1 AND auth_provider='local' AND status='inactive' AND password_hash IS NULL
        """, uid, profile.employee_no, profile.login_id, profile.name)
    if not await conn.fetchval("""
        SELECT EXISTS (SELECT FROM public.user_account WHERE user_id=$1 AND employee_no=$2
            AND login_id=$3 AND name=$4 AND dept_code=$5 AND auth_provider='local')
    """, uid, profile.employee_no, profile.login_id, profile.name, profile.department):
        raise Refused("Personnel changed")
