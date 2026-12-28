"""Disposable five-person LOCAL rehearsal. Never accepts real identities or credentials."""
import asyncio
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
import secrets
import sys
from unittest.mock import patch
from uuid import UUID, uuid4

import asyncpg

from candidate import Refused, audit, check_lab
from exercise import denied, fixture_options
from exercise_lifecycle import SyntheticAuthority
from lifecycle import Decision, Supply
from rag_api.auth.login import LoginService
from rag_shared.errors import ApiError


# Illustrative inputs for this fixture only. HR supervision is a department,
# not a new application role. Neither company nor grade is persisted as a DB fact.
PROFILES = (
    ("admin", "OPS", "sample-lead"),
    ("dept_manager", "HR", "sample-lead"),
    ("dept_manager", "FIN", "sample-lead"),
    ("employee", "FIN", "sample-staff"),
    ("employee", "LGL", "sample-staff"),
)


@dataclass(frozen=True)
class Person:
    company: UUID
    role: str
    department: str
    grade: str
    employee_no: str = field(repr=False)


def roster(company):
    return tuple(Person(company, *profile, "LAB" + uuid4().hex) for profile in PROFILES)


async def validate_roster(conn, company, people):
    await check_lab(conn)
    if not isinstance(company, UUID) or not company.int or len(people) != len(PROFILES):
        raise Refused("Unexpected fixture scope")
    seen = set()
    for person, profile in zip(people, PROFILES):
        number = person.employee_no
        if (person.company != company or (person.role, person.department, person.grade) != profile
                or not isinstance(number, str) or not number.startswith("LAB")
                or len(number) != 35 or not set(number[3:]) <= set("0123456789abcdef")
                or number in seen):
            raise Refused("Unapproved fixture profile")
        seen.add(number)
    departments = {p.department for p in people}
    rows = await conn.fetch("""
        SELECT dept_code FROM public.department
        WHERE is_active AND dept_code = ANY($1::text[]) FOR SHARE
    """, sorted(departments))
    if {r["dept_code"] for r in rows} != departments:
        raise Refused("Inactive or missing fixture department")
    if await conn.fetchval("""
        SELECT EXISTS (SELECT FROM public.user_account WHERE employee_no = ANY($1::text[]))
    """, sorted(seen)):
        raise Refused("Employee number already assigned")


async def create_team(conn, company, people, admin_id):
    # Serialize the entire synthetic batch, including the employee number check.
    async with conn.transaction():
        await check_lab(conn)
        await conn.execute("LOCK TABLE public.user_account IN SHARE ROW EXCLUSIVE MODE")
        await validate_roster(conn, company, people)
        if (await conn.fetchval("SELECT count(*) FROM public.user_account") != 1
                or not await conn.fetchval("""
                    SELECT EXISTS (SELECT FROM public.user_account
                      WHERE user_id=$1 AND status='active' AND role='admin'
                      AND dept_code=$2 AND auth_provider='local' AND employee_no IS NULL
                      AND password_hash IS NOT NULL)
                """, admin_id, people[0].department)):
            raise Refused("Require a single freshly enrolled administrator")
        await conn.execute("UPDATE public.user_account SET employee_no=$1 WHERE user_id=$2",
                           people[0].employee_no, admin_id)
        await audit(conn, admin_id, uuid4(), "signup", "demo_profile")
        accounts = []
        for person in people[1:]:
            uid = uuid4()
            login = "lab" + uid.hex[:18]
            password = secrets.token_urlsafe(28)
            await conn.execute("""
                INSERT INTO public.user_account
                    (user_id, login_id, email, employee_no, name, auth_provider, role, dept_code,
                     status, password_hash, approved_by, approved_at)
                VALUES ($1,$2,$3,$4,'Synthetic staff','local',$5,$6,'active',
                        public.crypt($7,public.gen_salt('bf',12)),$8,clock_timestamp())
            """, uid, login, login+"@example.invalid", person.employee_no, person.role,
                person.department, password, admin_id)
            await audit(conn, uid, uuid4(), "approve", "demo_profile", actor=admin_id)
            accounts.append((uid, login, password))
        return accounts


async def exercise(conn, service):
    await check_lab(conn)
    company = uuid4()
    people = roster(company)
    if await conn.fetchval("SELECT EXISTS (SELECT FROM public.user_account)"):
        raise Refused("Fresh clone required")
    for change in (dict(company=uuid4()), dict(grade="unknown"), dict(department="PUBLIC"),
                   dict(role="admin"), dict(employee_no=""), dict(employee_no=people[0].employee_no)):
        invalid = (*people[:-1], replace(people[-1], **change))
        await denied(validate_roster(conn, company, invalid))
    async with conn.transaction():
        await validate_roster(conn, company, people)
    # Check an invalid reference in this clone, then discard the test mutation.
    transaction = conn.transaction()
    await transaction.start()
    try:
        await conn.execute("UPDATE public.department SET is_active=false WHERE dept_code=$1",
                           people[-1].department)
        await denied(validate_roster(conn, company, people))
    finally:
        await transaction.rollback()
    print("PASS synthetic company, department, grade, role and employee number checks")

    authority = SyntheticAuthority()
    supply = Supply(authority)
    decision = Decision(uuid4(), uuid4(), authority.actor, "reserve", people[0].department,
                        datetime.now(timezone.utc) + timedelta(minutes=10))
    ref = authority.review(decision)
    admin_id = await supply.request(conn, ref, "reserve")
    initial = authority.inbox.pop(authority.actor)
    login = await conn.fetchval("SELECT login_id FROM public.user_account WHERE user_id=$1", admin_id)

    async def signin(identifier, password):
        return await service.verify(identifier, password, "127.0.0.45", trace_id="five-lab")

    await denied(signin(login, initial), ApiError)
    password = secrets.token_urlsafe(28)
    await supply.complete(conn, ref, initial, password)
    await denied(supply.complete(conn, ref, initial, password))
    # Failure after an insert must roll back the entire team, including the admin profile.
    with patch(__name__ + ".audit", side_effect=[None, RuntimeError("audit unavailable")]):
        await denied(create_team(conn, company, people, admin_id), RuntimeError)
    assert await conn.fetchval("SELECT count(*)=1 AND bool_and(employee_no IS NULL) FROM public.user_account")
    print("PASS failed profile audit rolls back every pending change")
    accounts = [(admin_id, login, password), *await create_team(conn, company, people, admin_id)]
    await denied(create_team(conn, company, people, admin_id))
    await denied(create_team(conn, company, roster(company), admin_id))
    assert await conn.fetchval("""
        SELECT count(*)=5 AND count(DISTINCT employee_no)=5 AND count(DISTINCT login_id)=5
        FROM public.user_account
    """)
    tokens = []
    for (uid, identifier, secret), person in zip(accounts, people):
        token = await signin(identifier, secret)
        session = await service.session(token)
        assert session and (session["user_id"], session["role"], session["dept_code"]) == (
            uid, person.role, person.department)
        tokens.append(token)
    assert len(set(tokens)) == 5
    assert await conn.fetchval("""
        SELECT count(*)=5 FROM public.auth_audit_log WHERE detail_json->>'event'='demo_profile'
    """)
    print("PASS one bootstrap, duplicate batch refused, five distinct LOCAL sessions and profiles")

    # Preserve the last administrator until the disposable DB is discarded.
    async with conn.transaction():
        await check_lab(conn)
        for uid, _, _ in accounts[1:]:
            assert await conn.fetchval("""
                UPDATE public.user_account SET status='inactive', password_hash=NULL
                 WHERE user_id=$1 AND role <> 'admin' RETURNING user_id
            """, uid) == uid
            await audit(conn, uid, uuid4(), "deactivate", "demo_retired", actor=admin_id)
    await service.logout(tokens[0])
    for token in tokens:
        assert await service.session(token) is None
    assert await conn.fetchval("""
        SELECT count(*)=1 AND bool_and(role='admin') FROM public.user_account WHERE status='active'
    """)
    assert not await conn.fetchval("SELECT EXISTS (SELECT FROM upmutok_auth.session WHERE token_hash IS NOT NULL)")
    history = await conn.fetch("SELECT detail_json::text AS detail FROM public.auth_audit_log")
    assert all(value not in row["detail"] for row in history
               for value in [initial, *tokens, *(a[2] for a in accounts)])
    print("PASS staff inactive, last admin preserved, zero usable sessions, no secrets in audit")


async def run(name):
    opts = fixture_options(name)
    async with asyncpg.create_pool(**opts, user="postgres", min_size=1, max_size=1) as db:
        async with db.acquire() as conn:
            async with asyncpg.create_pool(**opts, user="rag_auth", min_size=1, max_size=2) as auth:
                await exercise(conn, LoginService(auth, secrets.token_bytes(32)))


if __name__ == "__main__":
    try:
        asyncio.run(run(*sys.argv[1:]))
    except Exception as error:
        # Do not dump parameter values or DB errors into CI logs.
        print("FAIL disposable demo rehearsal", type(error).__name__, file=sys.stderr)
        raise SystemExit(1) from None
