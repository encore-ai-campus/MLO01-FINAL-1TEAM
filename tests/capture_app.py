"""실제 서버로 띄워 보는 앱(`uvicorn capture_app:app`). 인증만 흉내: `x-actor` 가 계정의 상태."""
from uuid import UUID

from fastapi import Request

from rag_api.main import create_app
from rag_shared.auth_context import AuthContext, get_auth_context, pinned_active_pack
from rag_shared.current_version import KST
from datetime import datetime


async def who(request: Request) -> AuthContext:
    status, common = request.headers.get("x-actor"), {"active_pack": pinned_active_pack(request), "snapshot_at": datetime.now(KST)}
    if status is None:
        return AuthContext(principal_type="anonymous", **common)
    return AuthContext(principal_type="user", user_id=UUID(int=int(request.headers.get("x-person", "1"))), status=status, dept_code="FIN", extra_depts=[], role="EMPLOYEE", **common)


app = create_app()
app.dependency_overrides[get_auth_context] = who
