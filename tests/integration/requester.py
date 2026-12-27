"""본체 DB 시험의 요청자 넣기(인증분리 계획 1.3). 본체에는 인증이 없어 요청자 정보는 `context.get_auth_context` 를 바꿔 끼워 넣습니다.

시험은 시험 계정의 로그인 ID(`login_id`)를 `X-Test-User` 헤더로 보내고(없으면 비로그인), 바꿔 끼운 함수가 그 계정의 상태·부서·겸직·역할을 DB 행에서
읽어 요청자 정보를 만듭니다. 로그인·토큰은 쓰지 않습니다. `install` 은 앱을 만드는 `main.create_app` 에 이 바꿔 끼움을 더합니다.
"""
from datetime import UTC, datetime

from fastapi import Request

from rag_api import main
from rag_api.auth import context
from rag_api.auth.context import AuthContext
from rag_shared.account_state import granted_depts
from rag_shared.auth_context import pinned_active_pack


async def requester(request: Request) -> AuthContext:
    state, login_id = request.app.state, request.headers.get("x-test-user")
    pack = pinned_active_pack(request)
    if not login_id:
        return AuthContext(principal_type="anonymous", active_pack=pack, snapshot_at=datetime.now(UTC))
    row = await state.pool.fetchrow(f"SELECT u.user_id, u.status, u.dept_code, u.extra_depts, u.role, {granted_depts('u')} AS granted_depts FROM user_account u WHERE u.login_id = $1", login_id)
    # DB 값은 소문자(v2.1), 요청자 정보는 API 표기(대문자). 인증 모듈이 하는 바꾸기와 같음
    status = "REVISION_REQ" if row["status"] == "revision_requested" else row["status"].upper()
    return AuthContext(principal_type="user", user_id=row["user_id"], status=status, dept_code=row["dept_code"],
                       extra_depts=list(row["extra_depts"]), granted_depts=list(row["granted_depts"]) if status == "ACTIVE" else [], role=row["role"].upper(), active_pack=pack,
                       snapshot_at=datetime.now(UTC))


def install(monkeypatch) -> None:
    real = main.create_app

    def create_app():
        app = real()
        app.dependency_overrides[context.get_auth_context] = requester
        return app
    monkeypatch.setattr(main, "create_app", create_app)


def headers(login_id) -> dict:
    return {"X-Test-User": login_id} if login_id else {}
