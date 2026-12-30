"""Consumer-only acceptance on a fresh isolated PG17 copy. Never exported to the service."""
import asyncio
from datetime import date, datetime, timedelta, timezone
import hashlib
from pathlib import Path
import secrets
import sys
from uuid import uuid4

import asyncpg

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
    print("PASS isolated history, single bootstrap, single consumption, activation audit, last admin")


if __name__ == "__main__":
    try:
        asyncio.run(run(sys.argv[1]))
    except Exception as exc:
        raise SystemExit("Fixture failed: " + type(exc).__name__) from None
