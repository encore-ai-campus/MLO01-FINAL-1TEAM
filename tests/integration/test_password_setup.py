"""Integration contract against a disposable PostgreSQL LOCAL account fixture."""
import asyncio
import json
import os
from secrets import token_urlsafe
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import asyncpg
import httpx
import pytest

from fastapi import FastAPI

from rag_api.auth import account_operations, routes
from rag_api.auth.login import LoginService, digest
from rag_shared.errors import ApiError, install_error_handlers


def test_setup_uses_single_token_and_preserves_login_contract():
    dsn = os.environ.get("UPMUTOK_PASSWORD_SETUP_TEST_DSN")
    if not dsn:
        pytest.skip("Disposable password_setup_fixture database is required")
    endpoint = urlsplit(dsn)
    assert endpoint.hostname in ("127.0.0.1", "::1", "localhost")
    assert endpoint.path == "/password_setup_fixture"
    asyncio.run(exercise(dsn))


async def exercise(dsn):
    owner = await asyncpg.connect(dsn)
    try:
        dsn_parts = urlsplit(dsn)
        settings = {"host": dsn_parts.hostname, "port": dsn_parts.port, "database": "password_setup_fixture"}
        async with (
            asyncpg.create_pool(user="rag_account_ops", **settings) as ops,
            asyncpg.create_pool(user="rag_auth", **settings) as auth,
        ):
            async def command(function, *args):
                result = await ops.fetchval(function, *args)
                return json.loads(result) if result is not None else None

            suffix = uuid4().hex[:10]
            dept, other = f"one{suffix}", f"two{suffix}"
            await owner.executemany("INSERT INTO department(dept_code,default_name,layer_group) VALUES($1,$2,'business')",
                                    [(dept, dept), (other, other)])

            async def staff(role, department):
                return await owner.fetchval(
                    """INSERT INTO user_account(login_id,name,role,dept_code,status)
                    VALUES($1,'fixture',$2,$3,'active') RETURNING user_id""",
                    f"{role}-{department.lower()}-{suffix}", role, department,
                )

            manager = await staff("dept_manager", dept)
            outsider = await staff("dept_manager", other)
            admin = await staff("admin", dept)
            identifier = f"employee-{suffix}"
            address = "192.0.2.1"
            register = await command("SELECT upmutok_accounts.register($1,$2,$3,$4)",
                                     manager, identifier, "Fixture", address)
            target = await owner.fetchval("SELECT user_id FROM user_account WHERE login_id=$1", identifier)
            assert register["status"] == "pending" and "initial_password" not in register
            assert await owner.fetchval("SELECT password_hash FROM user_account WHERE user_id=$1", target) is None

            await owner.execute(
                """INSERT INTO department(dept_code,default_name,layer_group) VALUES('HR','HR','admin')
                ON CONFLICT (dept_code) DO NOTHING"""
            )
            hr = await staff("dept_manager", "HR")
            await owner.execute("UPDATE user_account SET extra_depts=ARRAY['HR'] WHERE user_id=$1", outsider)
            hr_register = await command("SELECT upmutok_accounts.register($1,$2,$3,$4)",
                                        hr, f"hr-employee-{suffix}", "HR fixture", address)
            hr_target = await owner.fetchval("SELECT user_id FROM user_account WHERE login_id=$1",
                                            hr_register["login_id"])
            queue = "SELECT upmutok_accounts.pending($1)"
            approval = "SELECT upmutok_accounts.approve($1,$2,$3,$4,$5)"
            assert str(target) in {row["user_id"] for row in await command(queue, admin)}
            hr_queue = await command(queue, hr)
            assert {str(hr_target), str(target)} <= {row["user_id"] for row in hr_queue}
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await command(queue, outsider)
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await command(approval, outsider, hr_target, "HR", "employee", address)
            assert (await command(approval, hr, hr_target, dept, "admin", address))["status"] == "role_required"
            assert await owner.fetchval(
                "SELECT count(*) FROM auth_audit_log WHERE target_user_id=$1 AND action='acl_denied' "
                "AND detail_json->>'reason'='role_required'", hr_target,
            ) == 1
            hr_approved = await command(approval, hr, hr_target, dept, "new_hire", address)
            assert hr_approved["status"] == "password_setup_pending" and hr_approved["dept_code"] == dept
            assert await owner.fetchval("SELECT approved_by FROM user_account WHERE user_id=$1", hr_target) == hr
            assert str(hr_target) not in {row["user_id"] for row in await command(queue, hr)}

            review = "SELECT upmutok_accounts.review_application($1,$2,$3,$4,$5)"
            registration = "SELECT upmutok_accounts.register($1,$2,$3,$4)"
            for action, status, audit in (
                ("request_revision", "revision_requested", "signup_revision_requested"),
                ("reject", "rejected", "signup_reject"),
            ):
                applicant = await command(registration, manager, f"{action}-{suffix}", "Fixture", address)
                applicant_id = UUID(applicant["user_id"])
                with pytest.raises(asyncpg.InsufficientPrivilegeError):
                    await command(review, outsider, applicant_id, action, "부서 정보 확인", address)
                changed = await command(review, hr, applicant_id, action, "부서 정보 확인", address)
                assert changed["status"] == status
                assert await command(review, hr, applicant_id, action, "중복 요청", address) is None
                row = await owner.fetchrow(
                    "SELECT actor_user_id, detail_json FROM auth_audit_log WHERE target_user_id=$1 AND action=$2",
                    applicant_id, audit,
                )
                assert row["actor_user_id"] == hr and json.loads(row["detail_json"])["reason"] == "부서 정보 확인"

            elevated = await command(registration, manager, f"elevated-{suffix}", "Fixture", address)
            elevated_id = UUID(elevated["user_id"])
            await owner.execute("UPDATE user_account SET role='dept_manager' WHERE user_id=$1", elevated_id)
            assert str(elevated_id) not in {row["user_id"] for row in await command(queue, hr)}
            assert (await command(review, hr, elevated_id, "reject", "부서 정보 확인", address))["status"] == "role_required"


            first, second = (digest(token_urlsafe(32)) for _ in range(2))
            setup_token = token_urlsafe(32)
            third = digest(setup_token)
            issue = "SELECT upmutok_accounts.setup_issue($1,$2,$3,$4)"
            verify = "SELECT upmutok_accounts.setup_token($1,$2)"
            for actor in (manager, admin):
                with pytest.raises(asyncpg.InsufficientPrivilegeError):
                    await command(issue, actor, target, first, False)

            # Legacy pending users may still have a temporary verifier. Never infer
            # which existing active users were issued a temporary credential.
            await owner.execute("""UPDATE user_account SET password_hash=public.crypt(
                $2, public.gen_salt('bf', 10)) WHERE user_id=$1""", target, token_urlsafe(24))
            decisions = await asyncio.gather(*(
                command(approval, admin, target, dept, "employee", address) for _ in range(2)
            ))
            assert decisions.count(None) == 1
            approved = next(item for item in decisions if item is not None)
            assert await owner.fetchval("SELECT password_hash FROM user_account WHERE user_id=$1", target) is None
            assert approved["status"] == "password_setup_pending"
            pending = await command("SELECT upmutok_accounts.pending($1)", admin)
            assert not any(row["user_id"] == str(target) for row in pending)
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await command(issue, outsider, target, first, False)
            records = await command("SELECT upmutok_accounts.setup_list($1)", outsider)
            assert not any(row["user_id"] == str(target) for row in records)
            login = LoginService(auth, b"isolated-auth-fixture-key-only")
            password = "가나다 & trial!-012"
            with pytest.raises(ApiError, match="INVALID_CREDENTIALS"):
                await login.verify(identifier, password, address)

            await command(issue, manager, target, first, False)
            assert (await command(issue, admin, target, second, False))["status"] == "conflict"
            assert (await command(verify, first, None))["status"] == "valid"
            await owner.execute("""UPDATE upmutok_accounts.password_setup_token
                SET created_at=now()-interval '25 hours', expires_at=now()-interval '1 hour'
                WHERE user_id=$1""", target)
            assert (await command(verify, first, None))["status"] == "expired"
            await command(issue, admin, target, second, True)
            assert (await command(verify, first, None))["status"] == "revoked"
            await command(issue, manager, target, third, True)
            assert (await command(verify, second, None))["status"] == "revoked"
            assert (await command(verify, b"x" * 32, None))["status"] == "invalid"
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await ops.fetch("SELECT token_hash FROM upmutok_accounts.password_setup_token")
            api = FastAPI()
            api.include_router(account_operations.router)
            api.include_router(routes.router)
            install_error_handlers(api, lambda request: "setup-fixture")
            api.state.account_pool = ops
            api.state.login_service = login
            api.state.account_writes_enabled = True
            api.state.setup_password_min_length = 12
            api.state.login_origin = "https://setup-fixture.example"
            url = "/api/v1/auth/applications/password-setup"
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url=api.state.login_origin,
                                         headers={"Origin": api.state.login_origin}) as client:
                checked = await client.post(url + "/verify", json={"token": setup_token})
                assert checked.json() == {"status": "valid", "login_id": identifier, "min_length": 12}
                assert checked.headers["Cache-Control"] == "no-store"
                credentials = {"token": setup_token, "password": password, "confirmation": password}
                outcomes = await asyncio.gather(*(client.post(url + "/complete", json=credentials) for _ in range(2)))
                assert sorted(response.json()["status"] for response in outcomes) == ["completed", "used"]
                assert all("Set-Cookie" not in response.headers for response in outcomes)
                assert (await client.post(url + "/verify", json={"token": setup_token})).json()["status"] == "used"
                logged_in = await client.post("/api/v1/auth/login", json={"identifier": identifier, "password": password})
                assert logged_in.status_code == 200
                assert (await client.get("/api/v1/auth/me")).json()["user_id"] == str(target)
                assert (await client.post("/api/v1/auth/logout")).status_code == 204
                assert (await client.get("/api/v1/auth/me")).status_code == 401
            verifier = await owner.fetchval("SELECT password_hash FROM user_account WHERE user_id=$1", target)

            records = await command("SELECT upmutok_accounts.setup_list($1)", manager)
            record = next(row for row in records if row["user_id"] == str(target))
            assert record["link_status"] == "used" and not record["can_issue"]
            assert not ({"token","token_hash","password","password_hash"} & record.keys())
            events = await owner.fetch("SELECT action, detail_json FROM auth_audit_log WHERE target_user_id=$1", target)
            assert [row["action"] for row in events].count("password_setup_complete") == 1
            assert all(password not in row["detail_json"] and verifier not in row["detail_json"] for row in events)
            rate_query = "SELECT upmutok_accounts.setup_limit($1::text::inet)"
            rate_ip = "2001:db8::" + suffix[:4] + ":" + suffix[4:8] + ":" + suffix[8:]
            async with ops.acquire() as conn, conn.transaction():
                for _ in range(60):
                    assert await conn.fetchval(rate_query, rate_ip)
                assert not await conn.fetchval(rate_query, rate_ip)
    finally:
        await owner.close()
