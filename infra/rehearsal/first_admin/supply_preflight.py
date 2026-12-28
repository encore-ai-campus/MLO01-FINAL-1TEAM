"""Read-only, disconnected review of prerequisites. No enrollment authority or secret output."""
from dataclasses import dataclass
from uuid import UUID

from candidate import Refused, check_lab
from lifecycle import validate
from personnel import Profile


@dataclass(frozen=True, repr=False)
class ReviewPacket:
    # Supplied by an independent trusted approval adapter, never by form fields.
    approval: UUID
    snapshot: Profile
    designation: UUID
    identity_policy: UUID
    delivery_policy: UUID
    recovery_policy: UUID


async def inspect_reservation(conn, authority, directory, reference):
    """Check one consistent snapshot. Never cache or consume this as a write permit."""
    if conn.is_in_transaction():
        raise Refused("Independent read transaction required")
    async with conn.transaction(isolation="repeatable_read", readonly=True):
        await check_lab(conn)
        decision = validate(authority, reference, "reserve")
        if decision.subject is not None or decision.previous is not None:
            raise Refused("Unexpected prior account")
        profile = directory.resolve(decision)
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
        if profile.department in ("PUBLIC", "ALL_EMP") or not await conn.fetchval("""
            SELECT current_setting('transaction_read_only') = 'on'
                AND EXISTS (SELECT FROM public.department WHERE dept_code=$1 AND is_active)
                AND NOT EXISTS (SELECT FROM public.user_account)
                AND NOT EXISTS (SELECT FROM public.auth_audit_log
                                WHERE detail_json->>'source'='first_admin_lab')
        """, profile.department):
            raise Refused("Unavailable department or prior initialization")
        if validate(authority, reference, "reserve") != decision:
            raise Refused("Approval changed")
