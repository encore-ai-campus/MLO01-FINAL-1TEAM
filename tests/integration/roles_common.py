"""회사가 만든 역할의 통합 시험 공용: 계정을 만들고, 요청마다 그 계정의 지금 역할과 부서를 DB 에서 읽어 들어오는 두 앱."""
import json
import os
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from urllib.parse import urlsplit
from uuid import UUID, uuid5

import asyncpg
from test_company_view_rules import POLICIES, both_apps
from view_rules import ROLES

from rag_shared.auth_context import AuthContext


def uid(name: str) -> UUID:
    return uuid5(UUID(int=1), name)


async def add(conn, name: str, role: str = "employee", dept: str | None = "HR", extra=(), status: str = "active") -> UUID:
    await conn.execute("INSERT INTO account_role (role_id) VALUES ($1) ON CONFLICT DO NOTHING", role)
    await conn.execute("INSERT INTO user_account (user_id, login_id, name, requested_dept_code, dept_code, extra_depts, role, status, approved_at)"
                       " VALUES ($1, $2, $2, $3, $3, $4, $5, $6, NOW())", uid(name), f"role-{name}", dept, list(extra), role, status)
    return uid(name)


@asynccontextmanager
async def two_apps(monkeypatch):
    """(소유자 연결, APP, 접수 앱). 요청의 `x-actor` 는 `add` 로 만든 이름."""
    pools: list[asyncpg.Pool] = []

    async def sign_in(request) -> AuthContext:
        row = await pools[0].fetchrow("SELECT role, status, dept_code, extra_depts FROM user_account WHERE user_id = $1", uid(request.headers["x-actor"]))
        return AuthContext(principal_type="user", user_id=uid(request.headers["x-actor"]), status=row["status"].upper(), role=row["role"].upper(), dept_code=row["dept_code"],
                           extra_depts=list(row["extra_depts"]), active_pack=request.app.state.settings_snapshot.active_pack, snapshot_at=datetime.now(UTC))
    async with both_apps(monkeypatch, sign_in) as (owner, client, intake):
        dsn = urlsplit(os.environ["RAG_TEST_DATABASE_URL"])._replace(path="/" + await owner.fetchval("SELECT current_database()")).geturl()
        async with asyncpg.create_pool(dsn, min_size=1, max_size=4) as pool:
            pools.append(pool)
            yield owner, client, intake


async def put(client, actor: str, key: str, value: dict, version: int = 0) -> tuple[int, dict]:
    r = await client.put(f"{POLICIES}/{key}", headers={"x-actor": actor}, json={"version": version, "value": value, "reason": "역할 시험"})
    return r.status_code, r.json().get("error") or r.json()


def roles_with(**changes) -> dict:
    """기본값에서 역할을 더하거나 바꾼 `roles`."""
    return {"roles": ROLES["roles"] | changes}


async def audits(owner, action: str) -> list[dict]:
    rows = await owner.fetch("SELECT actor_user_id, target_user_id, detail_json::text AS d FROM auth_audit_log WHERE action = $1 ORDER BY created_at, log_id", action)
    return [{"actor": r["actor_user_id"], "target": r["target_user_id"], **json.loads(r["d"])} for r in rows]
