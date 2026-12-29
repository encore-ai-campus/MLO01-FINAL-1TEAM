"""Rehearse a reviewed HR snapshot with random synthetic data on a new empty clone."""
import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import secrets
import sys
from unittest.mock import patch
from uuid import uuid4

import asyncpg

from candidate import Refused, check_lab, require_ledger
from exercise import denied, fixture_options
from exercise_lifecycle import SyntheticAuthority
from lifecycle import Decision, Supply
from personnel import Directory, Profile, ReviewPacket
from supply_preflight import inspect_reservation
from rag_api.auth.login import LoginService
from rag_shared.errors import ApiError


class ReviewedAuthority(SyntheticAuthority):
    packet = None

    def reviewed_packet(self, reference):
        return self.packet


async def check_packet(conn, a, directory, ref, d, p):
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


async def exercise(db, service):
    authority = ReviewedAuthority()
    async with db.acquire() as conn:
        await check_lab(conn)
        # The official schema prevents storing a non-success result. Independently
        # check that the reader rejects it even if the supplied snapshot is bad.
        rows = await conn.fetch("""
            SELECT version, filename, checksum, result FROM db_release.migration_history ORDER BY version
        """)
        require_ledger(rows)
        for column, value in enumerate(("20261210_99", "unexpected.sql", "0" * 64, "failed")):
            snapshot = [list(row) for row in rows]
            next(row for row in snapshot if row[0] == "20261210_01")[column] = value
            try:
                require_ledger(snapshot)
            except Refused:
                continue
            raise AssertionError("Accepted an invalid ledger snapshot")
        try:
            async with conn.transaction():
                await conn.execute("""
                    UPDATE db_release.migration_history SET result='failed' WHERE version='20261210_01'
                """)
                raise AssertionError("Expected the success-only history constraint")
        except asyncpg.CheckViolationError as exc:
            if (exc.schema_name, exc.table_name, exc.constraint_name) != (
                "db_release", "migration_history", "migration_history_result_check"
            ):
                raise
        await check_lab(conn)
        print("PASS result CHECK rejected the write and rollback preserved all 17 entries")
        for change in ("version='20261210_99'", "checksum=repeat('0',64)"):
            tx = conn.transaction()
            await tx.start()
            try:
                assert await conn.execute(
                    f"UPDATE db_release.migration_history SET {change} WHERE version='20261210_01'"
                ) == "UPDATE 1"
                assert await conn.fetchval("SELECT count(*) FROM db_release.migration_history") == 17
                await denied(check_lab(conn))
            finally:
                await tx.rollback()
            await check_lab(conn)
        print("PASS exact 16+1 ledger, wrong version with same count, checksum, result and rollback")
        dept = await conn.fetchval("""
            SELECT dept_code FROM public.department WHERE is_active
            AND dept_code NOT IN ('PUBLIC','ALL_EMP') ORDER BY dept_code LIMIT 1
        """)
        profile = Profile(uuid4(), authority.actor, uuid4(), dept, "sample-grade",
                          uuid4().hex, "lab" + uuid4().hex, "Synthetic " + uuid4().hex)
        directory = Directory(profile.company, frozenset({(dept, profile.position)}), (profile,))
        base = Decision(uuid4(), uuid4(), authority.actor, "reserve", dept,
                        datetime.now(timezone.utc) + timedelta(minutes=5), profile_ref=profile.reference)
        ref = authority.review(base)
        await check_packet(conn, authority, directory, ref, base, profile)
        supply = Supply(authority, directory=directory)
        reviewed = authority.packet
        authority.packet = None
        await denied(supply.request(conn, ref, "reserve"))
        authority.packet = reviewed
        drift = replace(reviewed, identity_policy=uuid4())
        with patch.object(authority, "reviewed_packet", side_effect=[reviewed, drift]):
            await denied(supply.request(conn, ref, "reserve"))
        assert not authority.inbox and not await conn.fetchval("SELECT EXISTS (SELECT FROM user_account)")
        print("PASS missing review and policy drift under lock rolled back")
        other = replace(profile, reference=uuid4(), recipient=uuid4())
        for roster in ((replace(profile, company=uuid4()),), (replace(profile, position="unknown"),),
                       (replace(profile, recipient=uuid4()),), (replace(profile, department="PUBLIC"),),
                       (replace(profile, employee_no=" "),), (replace(profile, login_id="UPPER"),),
                       (profile, replace(other, employee_no=uuid4().hex)),
                       (profile, replace(other, login_id="lab" + uuid4().hex))):
            invalid = Supply(authority, directory=replace(directory, roster=roster))
            await denied(invalid.request(conn, ref, "reserve"))
        await denied(Supply(authority).request(conn, ref, "reserve"))
        await denied(supply.request(conn, authority.review(base, profile_ref=None), "reserve"))
        await denied(supply.request(conn, authority.review(base, profile_ref=uuid4()), "reserve"))
        with patch("lifecycle.record", side_effect=RuntimeError("audit unavailable")):
            await denied(supply.request(conn, ref, "reserve"), RuntimeError)
        assert not authority.inbox and not await conn.fetchval("SELECT EXISTS (SELECT FROM user_account)")
        print("PASS scope, grade, department, recipient, duplicate staff numbers and logins, audit rollback")

    async def reserve():
        async with db.acquire() as conn:
            try:
                return await supply.request(conn, ref, "reserve")
            except Refused:
                return None

    winners = [u for u in await asyncio.gather(reserve(), reserve()) if u]
    assert len(winners) == 1
    uid = winners[0]
    async with db.acquire() as conn:
        await denied(inspect_reservation(conn, authority, directory, ref))
        print("PASS existing reservation disallows repeat preflight")
        await denied(supply.request(conn, authority.review(base), "reserve"))
        old = authority.inbox.pop(authority.actor)
        reissue = dict(operation="reissue", subject=uid, previous=ref)
        bypass = authority.review(base, **reissue, profile_ref=None)
        await denied(Supply(authority).request(conn, bypass, "reissue"))
        next_ref = authority.review(base, **reissue)
        await denied(supply.request(conn, next_ref, "reissue"))  # stale packet for previous decision
        reissued = replace(reviewed, approval=next_ref)
        changed = replace(reissued, delivery_policy=uuid4())
        with patch.object(authority, "reviewed_packet", side_effect=[reissued, reissued, changed]):
            await denied(supply.request(conn, next_ref, "reissue"))
        assert not authority.inbox and await conn.fetchval("""
            SELECT EXISTS (SELECT FROM user_account WHERE user_id=$1 AND status='inactive'
                           AND password_hash IS NULL)
        """, uid)
        assert await conn.fetchval("""
            SELECT count(*) FROM auth_audit_log WHERE target_user_id=$1
            AND detail_json->>'event'='delivery_failed'
        """, uid) == 1
        next_ref = authority.review(base, operation="reissue", subject=uid, previous=next_ref)
        authority.packet = replace(reviewed, approval=next_ref)
        assert await supply.request(conn, next_ref, "reissue") == uid
        initial = authority.inbox.pop(authority.actor)
        secret = secrets.token_urlsafe(32)

        async def signin(value):
            return await service.verify(profile.login_id, value, "127.0.0.44", trace_id="profile-lab")

        await denied(signin(initial), ApiError)
        approved = authority.packet
        for field in ("designation", "identity_policy", "delivery_policy", "recovery_policy"):
            authority.packet = replace(approved, **{field: uuid4()})
            await denied(supply.complete(conn, next_ref, initial, secret))
        authority.packet = replace(approved, snapshot=replace(profile, reference=uuid4()))
        await denied(supply.complete(conn, next_ref, initial, secret))
        await denied(signin(secret), ApiError)
        authority.packet = approved
        print("PASS delivery blocked after commit, fresh reissue, policy and HR drift at activation")
        await denied(supply.complete(conn, next_ref, old, secret))
        await conn.execute("UPDATE user_account SET employee_no=NULL WHERE user_id=$1", uid)
        await denied(supply.complete(conn, next_ref, initial, secret))
        await conn.execute("UPDATE user_account SET employee_no=$1 WHERE user_id=$2", profile.employee_no, uid)
        await supply.complete(conn, next_ref, initial, secret)
        await denied(supply.complete(conn, next_ref, initial, secret))
        token = await signin(secret)
        account = await service.session(token)
        assert (account["user_id"], account["role"], account["dept_code"]) == (uid, "admin", dept)
        await service.logout(token)
        assert await service.session(token) is None
        logs = await conn.fetch("SELECT detail_json::text AS detail FROM public.auth_audit_log")
        assert all(s not in row["detail"] for row in logs for s in
                   (profile.name, profile.employee_no, profile.login_id, old, initial, secret, token))
        print("PASS concurrent first issue, reissue binding, identity drift, first change, session disposal")


async def run(name):
    opts = fixture_options(name)
    async with asyncpg.create_pool(**opts, user="postgres", min_size=1, max_size=2) as db:
        async with asyncpg.create_pool(**opts, user="rag_auth", min_size=1, max_size=2) as auth:
            await exercise(db, LoginService(auth, secrets.token_bytes(32)))


if __name__ == "__main__":
    try:
        asyncio.run(run(*sys.argv[1:]))
    except Exception as error:
        print("FAIL personnel rehearsal", type(error).__name__, file=sys.stderr)
        raise SystemExit(1) from None
