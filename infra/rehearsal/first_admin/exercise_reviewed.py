"""Consumer-only acceptance on a fresh isolated PG17 copy. Never exported to the service."""
import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch
from datetime import date, datetime, timedelta, timezone
import hashlib
from pathlib import Path
import secrets
import sys
from uuid import uuid4

import asyncpg
import bcrypt

from rag_api.auth.login import COOKIE, LoginService, digest
from rag_api.auth.managed_accounts import decide, provision, submit, transition

from exercise import fixture_options
from migrate_v21 import pending, read_plan
from rag_api.auth.reviewed_enrollment import (
    Binding, EnrollmentBlocked, Profile, Review, bootstrap, consume,
)

ROOT = Path(__file__).resolve().parents[2] / "database"


class Synthetic:
    isolated = True
    minimum_length = 16
    hr_department = "HR"

    def __init__(self):
        self.company = uuid4()
        self.profile = Profile(self.company, uuid4(), uuid4(), "pc" + uuid4().hex[:12],
                               "Synthetic", uuid4().hex, self.hr_department, "fixture",
                               None, date.today(), "admin")
        p = self.profile
        now = datetime.now(timezone.utc)
        evidence = Binding(
            self.company, p.recipient, p.version, p.fingerprint(), uuid4(), uuid4(),
            uuid4(), uuid4(), uuid4(), uuid4(), uuid4(), "isolated-only",
            hashlib.sha256(uuid4().bytes).hexdigest(), hashlib.sha256(uuid4().bytes).hexdigest(),
            "admin", "local", self.minimum_length, now + timedelta(minutes=5),
        )
        self.review = Review(evidence, evidence, p.recipient, "DEPLOYED", uuid4(),
                             None, now + timedelta(minutes=2), None, self.hr_department)
        self.proof = None

    async def authorized(self, c):
        return await c.fetchval("SHOW cluster_name") == "local-init-disposable"

    async def attest(self, c, approval, operation):
        assert approval == self.review.approved.approval
        return self.review

    async def deliver(self, recipient, approval, secret):
        assert recipient == self.profile.recipient and approval == self.review.approved.approval
        assert self.proof is None
        self.proof = secret


async def exercise_resubmission(c, pool, admin):
    """Only run after the empty PG17 fixture has completed administrator setup."""
    actor = dict(user_id=admin.profile.recipient, role="admin", dept_code="HR")
    token = secrets.token_urlsafe(32)
    request = SimpleNamespace(cookies={COOKIE: token}, app=SimpleNamespace(
        state=SimpleNamespace(login_service=LoginService(pool, secrets.token_bytes(32)))))
    await c.execute("""
        INSERT INTO upmutok_auth.session(user_id,token_hash,created_at,last_seen,expires_at)
        VALUES ($1,$2,now(),now(),now()+interval '10 minutes')
    """, actor["user_id"], digest(token))
    head, hr = uuid4(), uuid4()
    manager = dict(user_id=head, role="dept_manager", dept_code="FIN")
    for uid, dept in ((head, "FIN"), (hr, "HR")):
        hashed = bcrypt.hashpw(secrets.token_urlsafe(24).encode(), bcrypt.gensalt()).decode()
        await c.execute("""
            INSERT INTO public.user_account(user_id,login_id,name,employee_no,dept_code,role,
                                            status,auth_provider,password_hash,approved_at)
            VALUES ($1,$2,'Synthetic',$3,$4,'dept_manager','active','local',$5,now())
        """, uid, uuid4().hex[:16], uuid4().hex, dept, hashed)

    for action in ("reject", "cancel"):
        ctl = Synthetic()
        ctl.company = admin.company
        person = ctl.profile = replace(ctl.profile, company=ctl.company, manager=head,
                                       role="employee", department="FIN")
        await c.execute("""
            INSERT INTO upmutok_accounts.current_personnel
            VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,true)
        """, *vars(person).values())

        async def publish(key):
            b = replace(ctl.review.approved, approval=uuid4(), company=ctl.company, reviewer=hr,
                        role=person.role, hr_snapshot_sha256=person.fingerprint())
            ctl.review = Review(b, b, person.recipient, "DEPLOYED", head, None,
                                ctl.review.deadline, head, "HR", key)
            await c.execute("""
                INSERT INTO upmutok_accounts.approved_enrollment
                VALUES ($1,$2,$3,$4,$5,$6,$7,NULL,$4,'HR',NULL)
            """, b.approval, person.recipient, hr, head, person.fingerprint(), b.expires, ctl.review.deadline)
            return b.approval

        old = (await submit(c, ctl, manager, person.recipient))["id"]
        previous = await publish(old)
        async with c.transaction():
            await decide(c, actor if action == "reject" else manager, old, action)
        current = (await submit(c, ctl, manager, person.recipient))["id"]

        async def blocked():
            try:
                await provision(c, ctl, request, actor, current)
            except EnrollmentBlocked:
                return
            raise AssertionError("Unexpected issuance")

        await blocked()  # Only the closed application's review is available.
        fresh = await publish(current)
        await blocked()  # Both reviews are valid. Never pick the latest.
        assert ctl.proof is None
        assert not await c.fetchval("SELECT true FROM public.user_account WHERE user_id=$1", person.recipient)
        withdraw = "UPDATE upmutok_accounts.approved_enrollment SET revoked_at=now() WHERE approval=$1"
        try:
            async with c.transaction():
                await c.execute(withdraw, previous)
                raise InterruptedError
        except InterruptedError:
            pass
        await blocked()
        await c.execute(withdraw, previous)
        assert await c.fetchval("""
            SELECT count(*) FROM public.auth_audit_log
            WHERE detail_json->>'event'='approval_withdrawn' AND detail_json->>'approval'=$1
        """, str(previous)) == 1
        # A delayed HR import commits between the first lookup and the
        # application row lock. The consumer must repeat the uniqueness check.
        late = uuid4()
        attest = ctl.attest

        async def overlap(conn, approval, operation):
            async with pool.acquire() as producer:
                await producer.execute("""
                    INSERT INTO upmutok_accounts.approved_enrollment
                    SELECT $1,target,reviewer,requester,snapshot,expires,deadline,NULL,
                           department_owner,hr_department,NULL
                    FROM upmutok_accounts.approved_enrollment WHERE approval=$2
                """, late, previous)
            return await attest(conn, approval, operation)

        with patch.object(ctl, "attest", overlap):
            await blocked()
        assert await c.fetchval("SELECT status FROM upmutok_accounts.application WHERE id=$1", current) == "pending"
        assert ctl.proof is None
        assert await c.execute(withdraw, late) == "UPDATE 1"
        await provision(c, ctl, request, actor, current)
        await blocked()
        assert ctl.proof and await c.fetchval("""
            SELECT count(*) FROM upmutok_accounts.application a
            JOIN upmutok_accounts.password_setup_token t ON t.token_id=a.approval
            WHERE a.id=$1 AND a.approval=$2 AND a.status='approved' AND t.user_id=$3
        """, current, fresh, person.recipient) == 1
        if action == "cancel":
            fresh_password = secrets.token_urlsafe(24)
            await consume(c, ctl, ctl.proof, password=fresh_password, confirmation=fresh_password)
            await exercise_changes(c, ctl, actor, person)
    print("PASS rejected/cancelled, stale only, overlap and late import, withdrawal rollback, audited replacement, one issuance")


async def exercise_changes(c, ctl, actor, person):
    target = person.recipient

    async def change(action):
        async with c.transaction():
            return await transition(c, ctl, actor, target, action)

    async def deny(action):
        try:
            await change(action)
        except EnrollmentBlocked:
            return
        raise AssertionError("Action without matching HR approval")

    await c.execute("""
        INSERT INTO upmutok_auth.session(user_id,token_hash,created_at,last_seen,expires_at)
        VALUES ($1,$2,now(),now(),now()+interval '10 minutes')
    """, target, secrets.token_bytes(32))
    assert (await change("revoke-sessions"))["status"] == "revoked"
    assert not await c.fetchval("SELECT true FROM upmutok_auth.session WHERE user_id=$1 AND revoked_at IS NULL", target)
    await change("lock")
    await deny("activate")
    await change("unlock")
    await change("deactivate")
    await deny("activate")

    async def reviewed(conn, profile, action, administrator):
        assert profile == person and administrator == actor["user_id"]
        return uuid4()

    ctl.consume_change = reviewed
    assert (await change("activate"))["status"] == "active"
    await deny("activate")
    await deny("sync-role")
    # A reverse HR transition must be rejected before any approval is consumed.
    async with c.transaction():
        assert await c.execute(
            "UPDATE upmutok_accounts.current_personnel SET role='new_hire' WHERE recipient=$1", target
        ) == "UPDATE 1"
        await deny("sync-role")
        assert await c.fetchval("SELECT role FROM public.user_account WHERE user_id=$1", target) == person.role
        await c.execute("UPDATE upmutok_accounts.current_personnel SET role=$2 WHERE recipient=$1",
                        target, person.role)
    await c.execute("UPDATE public.user_account SET role='new_hire' WHERE user_id=$1", target)
    assert (await change("sync-role"))["status"] == "updated"
    await deny("sync-role")
    assert await c.fetchval("""
        SELECT count(*) FROM public.auth_audit_log WHERE target_user_id=$1
        AND detail_json->>'event' IN ('sync-role','activate','revoke-sessions')
    """, target) == 3
    print("PASS session revocation, lock, HR-required activation and role reconciliation, audit")


async def run(name):
    opts = fixture_options(name)
    controls = Synthetic()
    async with asyncpg.create_pool(**opts, user="postgres", min_size=2, max_size=3) as pool:
        async with pool.acquire() as c:
            assert await controls.authorized(c) and c.get_server_version().major == 17
            assert not await c.fetchval("SELECT EXISTS(SELECT FROM public.user_account)")
            plan = read_plan({p.name: p.read_bytes() for p in (ROOT / "migrations/v2.1").glob("*.sql")})
            history = await c.fetch("""
                SELECT version,filename,checksum FROM db_release.migration_history
                WHERE result='success' ORDER BY version
            """)
            assert await c.fetchval("SELECT count(*) FROM db_release.migration_history") == len(history) == 27
            assert history[16]["version"] == "20261223_04"
            pending(plan, {v: [f, h] for v, f, h in history})  # allow only future, unapplied suffixes
            async with c.transaction():
                await c.execute((ROOT / "proposals/local-auth/reviewed-enrollment.sql").read_text("utf8"))
                p, r = controls.profile, controls.review
                b = r.approved
                await c.execute("""
                    INSERT INTO upmutok_accounts.current_personnel
                    VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,true)
                """, *vars(p).values())
                await c.execute("""
                    INSERT INTO upmutok_accounts.approved_enrollment
                    VALUES ($1,$2,$3,$4,$5,$6,$7,NULL,NULL,$8,NULL)
                """, b.approval, p.recipient, b.reviewer, r.requester, p.fingerprint(),
                    b.expires, r.deadline, r.hr_department)

            async def once(action):
                async with pool.acquire() as worker:
                    try:
                        await action(worker)
                        return 1
                    except EnrollmentBlocked:
                        return 0

            async def reserve(worker):
                await bootstrap(worker, controls, b.approval)

            async def complete(worker):
                fresh = secrets.token_urlsafe(24)
                await consume(worker, controls, controls.proof, password=fresh, confirmation=fresh)

            for operation in (reserve, complete):
                assert sum(await asyncio.gather(once(operation), once(operation))) == 1
            assert await c.fetchval("SELECT count(*) FROM public.user_account WHERE status='active'") == 1
            assert await c.fetchval("""
                SELECT count(*) FROM public.auth_audit_log WHERE detail_json->>'event'='activated'
            """) == 1
            try:
                await c.execute("UPDATE public.user_account SET status='inactive'")
            except asyncpg.CheckViolationError:
                pass
            else:
                raise AssertionError("Last administrator removed")
            await exercise_resubmission(c, pool, controls)
    print("PASS isolated history, single bootstrap, single consumption, activation audit, last admin")


if __name__ == "__main__":
    try:
        asyncio.run(run(sys.argv[1]))
    except Exception as exc:
        raise SystemExit("Fixture failed: " + type(exc).__name__) from None
