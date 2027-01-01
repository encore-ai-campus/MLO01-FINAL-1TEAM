"""계정의 역할 · 이용 종료일을 바꾸는 요청과 역할 이름이 든 설정의 저장이 한 줄로 서는 자리. 서로를 내리거나 끝내 마지막 한 사람까지 사라지거나, 빼는 역할이 그 사이에 붙는 것을 막음."""
from typing import Any

from rag_shared.account_state import ACCOUNT_LOCK, lock_accounts, usable
from rag_shared.auth_context import AuthContext

__all__ = ["ACCOUNT_LOCK", "current_actor", "lock_accounts"]
_ACTOR_SQL = f"SELECT u.role, u.dept_code, u.extra_depts FROM user_account u WHERE u.user_id = $1 AND {usable('u')}"


async def current_actor(conn, ctx: AuthContext) -> AuthContext | None:
    """요청자의 지금 역할과 부서. 기다리는 사이에 꺼졌거나 이용 종료일이 지났으면 None."""
    row: Any = await conn.fetchrow(_ACTOR_SQL, ctx.user_id)
    if row is None:
        return None
    return ctx.model_copy(update={"role": row["role"].upper(), "dept_code": row["dept_code"], "extra_depts": list(row["extra_depts"])})
