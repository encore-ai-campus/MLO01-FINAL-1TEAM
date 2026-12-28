"""Synthetic read-only readiness checks on a disposable clone."""
import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import sys
from uuid import uuid4

import asyncpg
from candidate import check_lab
from exercise import denied, fixture_options
from exercise_lifecycle import SyntheticAuthority
from lifecycle import Decision, Supply
from personnel import Directory, Profile
from supply_preflight import ReviewPacket, inspect_reservation


class Fixture(SyntheticAuthority):
    packet = None

    def reviewed_packet(self, reference):
        return self.packet


async def exercise(conn):
    await check_lab(conn)
    a = Fixture()
    dept = await conn.fetchval("""SELECT dept_code FROM public.department WHERE is_active
                                AND dept_code NOT IN ('PUBLIC','ALL_EMP') ORDER BY dept_code LIMIT 1""")
    p = Profile(uuid4(), a.actor, uuid4(), dept, "sample-grade", uuid4().hex,
                "lab" + uuid4().hex, "Synthetic " + uuid4().hex)
    directory = Directory(p.company, frozenset({(dept, p.position)}), (p,))
    d = Decision(uuid4(), uuid4(), a.actor, "reserve", dept,
                 datetime.now(timezone.utc) + timedelta(minutes=5), profile_ref=p.reference)
    ref = a.review(d)
    packet = ReviewPacket(ref, p, uuid4(), uuid4(), uuid4(), uuid4())

    def check(key=ref):
        return inspect_reservation(conn, a, directory, key)

    await denied(check())
    for field in ("designation", "identity_policy", "delivery_policy", "recovery_policy"):
        a.packet = replace(packet, **{field: None})
        await denied(check())
    for change in (dict(reference=uuid4()), dict(recipient=uuid4()), dict(company=uuid4()),
                   dict(position="other"), dict(employee_no=uuid4().hex), dict(login_id="other")):
        a.packet = replace(packet, snapshot=replace(p, **change))
        await denied(check())
    a.packet = packet
    await denied(check(a.review(d)))
    await denied(check(a.review(d, expires=datetime.now(timezone.utc) - timedelta(seconds=1))))
    await denied(check(a.review(d, recipient=uuid4())))
    await check()
    assert not a.inbox and not await conn.fetchval("SELECT EXISTS (SELECT FROM public.user_account)")
    print("PASS read-only review, required policy references, exact HR snapshot, expiry and identity")
    await Supply(a, directory=directory).request(conn, ref, "reserve")
    await denied(check())
    print("PASS existing reservation disallows repeat preflight")


async def run(db):
    conn = await asyncpg.connect(**fixture_options(db), user="postgres")
    try:
        await exercise(conn)
    finally:
        await conn.close()


if __name__ == "__main__":
    try:
        asyncio.run(run(*sys.argv[1:]))
    except Exception as error:
        print("FAIL preflight", type(error).__name__, file=sys.stderr)
        raise SystemExit(1) from None
