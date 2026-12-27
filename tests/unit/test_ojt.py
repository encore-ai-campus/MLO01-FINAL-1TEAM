"""OJT 추천 질문 조회(GET /api/v1/ojt/questions) 단위 시험(설정 계획 v0.2 4절 B · 5절)."""
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from fakes import settings_snapshot
from asgi_client import request
from fastapi import Request

from rag_api.auth.context import AuthContext, get_auth_context
from rag_api.main import create_app
from rag_api.settings.departments import QADepartments
from rag_api.settings.snapshot import AppSettingsSnapshot
from rag_shared.errors import ApiError

pytestmark = pytest.mark.usefixtures("open_accounts")

URL = "/api/v1/ojt/questions"
NOW = datetime(2026, 12, 9, tzinfo=UTC)
UID = UUID("00000000-0000-0000-0000-000000000101")
FIN_QUESTIONS = ["법인카드 정산 기한은 언제인가요?", "출장비 증빙은 무엇이 필요한가요?"]
HR_QUESTIONS = ["연차 신청은 며칠 전에 하나요?"]
PUBLIC_QUESTIONS = [
    "우리 회사의 주요 사업과 사내 정보지식플랫폼 이용 안내를 알려주세요.",
    "신규 입사자 계정 등록 및 회원가입 승인 절차는 어떻게 되나요?",
    "사내 문서 보안 등급(A~D급) 기준과 공개 문서 열람 범위는 어떻게 되나요?",
]


def _snapshot(*, ojt_map=None, public_questions=PUBLIC_QUESTIONS, active_pack="it_service"):
    return AppSettingsSnapshot(
        active_pack=active_pack,
        active_packs_version=1,
        public_ojt_questions=tuple(public_questions),
        public_ojt_version=1,
        pack_gate_enforce=False,
        pack_gate_version=1,
        departments={},
        qa_departments=QADepartments({}, ojt_map) if ojt_map is not None else None,
        fingerprint="unit-fp",
    )


def _user(*, status="ACTIVE", role="EMPLOYEE", dept_code="FIN", extra_depts=(), user_id=UID):
    return AuthContext(
        principal_type="user",
        user_id=user_id,
        status=status,
        dept_code=dept_code,
        extra_depts=list(extra_depts),
        role=role,
        active_pack="it_service",
        snapshot_at=NOW,
    )


def _app(resolver=None, *, ojt_map=None, public_questions=PUBLIC_QUESTIONS, direct_override=False, include_snapshot=True):
    app = create_app(auth_resolver=None if direct_override else resolver)
    if direct_override and resolver is not None:
        app.dependency_overrides[get_auth_context] = resolver
    app.state.rate_limiter = SimpleNamespace(consume=AsyncMock())
    if include_snapshot:
        app.state.settings_snapshot = _snapshot(ojt_map=ojt_map, public_questions=public_questions)
    else:
        app.state.active_pack = "it_service"
    return app


@pytest.mark.parametrize("role", ["ADMIN", "DEPT_MANAGER", "EMPLOYEE", "NEW_HIRE"])
def test_active_roles_get_primary_department_questions_and_ignore_extra_or_query(role):
    async def resolver(_request):
        return _user(role=role, dept_code="FIN", extra_depts=[] if role == "ADMIN" else ["HR"])  # 시스템 관리자는 겸직이 없음

    app = _app(resolver, ojt_map={"FIN": FIN_QUESTIONS, "HR": HR_QUESTIONS})
    res = request(app, "GET", URL, params={"dept_code": "HR"})
    assert res.status_code == 200
    assert res.headers["Cache-Control"] == "private, no-store"
    body = res.json()
    assert body["trace_id"].startswith("ojt-")
    assert body["audience"] == "department"
    assert body["dept_code"] == "FIN"
    assert body["questions"] == FIN_QUESTIONS
    app.state.rate_limiter.consume.assert_not_awaited()


def test_active_without_primary_dept_or_unknown_dept_or_malformed_jsonb():
    async def no_dept(_request):
        return _user(dept_code=None)

    app_none = _app(no_dept, ojt_map={"FIN": FIN_QUESTIONS})
    res_none = request(app_none, "GET", URL)
    assert res_none.status_code == 200
    assert res_none.headers["Cache-Control"] == "private, no-store"
    assert res_none.json()["audience"] == "department"
    assert res_none.json()["dept_code"] is None
    assert res_none.json()["questions"] == []
    assert res_none.json()["trace_id"].startswith("ojt-")

    async def unknown_dept(_request):
        return _user(dept_code="UNKNOWN")

    app_unknown = _app(unknown_dept, ojt_map={"FIN": FIN_QUESTIONS})
    res_unknown = request(app_unknown, "GET", URL)
    assert res_unknown.status_code == 200
    assert res_unknown.headers["Cache-Control"] == "private, no-store"
    assert res_unknown.json()["audience"] == "department"
    assert res_unknown.json()["dept_code"] == "UNKNOWN"
    assert res_unknown.json()["questions"] == []

    for bad in ({"bad": 1}, ["정상 질문", 123], ["정상 질문", True], "문자열"):
        async def fin_user(_request):
            return _user(dept_code="FIN")

        app_bad = _app(fin_user, ojt_map={"FIN": bad})
        res_bad = request(app_bad, "GET", URL)
        assert res_bad.status_code == 200
        assert res_bad.headers["Cache-Control"] == "private, no-store"
        assert res_bad.json()["audience"] == "department"
        assert res_bad.json()["dept_code"] == "FIN"
        assert res_bad.json()["questions"] == []


@pytest.mark.parametrize("actor", [
    None,
    AuthContext(principal_type="system", active_pack="it_service", snapshot_at=NOW),
    _user(status="PENDING", role=None, dept_code=None),
    _user(status="REVISION_REQ", role=None, dept_code=None),
    _user(status="REJECTED", role=None, dept_code=None),
])
def test_public_audiences_return_public_questions_with_no_store_and_no_rate_limit(actor):
    async def resolver(_request):
        return actor

    app = _app(None if actor is None else resolver, ojt_map={"FIN": FIN_QUESTIONS})
    res = request(app, "GET", URL)
    assert res.status_code == 200
    assert res.headers["Cache-Control"] == "private, no-store"
    body = res.json()
    assert body["trace_id"].startswith("ojt-")
    assert body["audience"] == "public"
    assert body["dept_code"] is None
    assert body["questions"] == PUBLIC_QUESTIONS
    app.state.rate_limiter.consume.assert_not_awaited()


@pytest.mark.parametrize("status, code, message", [
    (401, "UNAUTHENTICATED", "만료된 토큰입니다."),
    (403, "ACCOUNT_INACTIVE", "중지된 계정입니다."),
])
def test_auth_module_errors_pass_through_with_ojt_trace(status, code, message):
    async def resolver(_request):
        raise ApiError(status, code, message)

    app = _app(resolver, ojt_map={"FIN": FIN_QUESTIONS})
    res = request(app, "GET", URL)
    assert res.status_code == status
    assert res.headers["Cache-Control"] == "no-store"
    assert res.headers.get("WWW-Authenticate") == ("Bearer" if status == 401 else None)
    err = res.json()["error"]
    assert err["code"] == code and err["message"] == message and err["trace_id"].startswith("ojt-")


@pytest.mark.parametrize("ctx", [
    "not-a-context",
    AuthContext.model_construct(principal_type="user", user_id=UID, status=None, role="EMPLOYEE", dept_code="FIN",
                                extra_depts=[], active_pack="it_service", snapshot_at=NOW),
    AuthContext.model_construct(principal_type="user", user_id=UID, status="UNKNOWN", role="EMPLOYEE", dept_code="FIN",
                                extra_depts=[], active_pack="it_service", snapshot_at=NOW),
    AuthContext.model_construct(principal_type="user", user_id=None, status="ACTIVE", role="EMPLOYEE", dept_code="FIN",
                                extra_depts=[], active_pack="it_service", snapshot_at=NOW),
    AuthContext.model_construct(principal_type="user", user_id=str(UID), status="ACTIVE", role="EMPLOYEE", dept_code="FIN",
                                extra_depts=[], active_pack="it_service", snapshot_at=NOW),
    AuthContext.model_construct(principal_type="user", user_id=None, status="PENDING", role=None, dept_code=None,
                                extra_depts=[], active_pack="it_service", snapshot_at=NOW),
    AuthContext.model_construct(principal_type="user", user_id=UID, status="ACTIVE", role=None, dept_code="FIN",
                                extra_depts=[], active_pack="it_service", snapshot_at=NOW),
    AuthContext.model_construct(principal_type="user", user_id=UID, status="ACTIVE", role=["EMPLOYEE"], dept_code="FIN",
                                extra_depts=[], active_pack="it_service", snapshot_at=NOW),
    AuthContext.model_construct(principal_type="user", user_id=UID, status="ACTIVE", role="EMPLOYEE", dept_code="",
                                extra_depts=[], active_pack="it_service", snapshot_at=NOW),
    AuthContext.model_construct(principal_type="user", user_id=UID, status="ACTIVE", role="EMPLOYEE", dept_code="   ",
                                extra_depts=[], active_pack="it_service", snapshot_at=NOW),
    AuthContext.model_construct(principal_type="user", user_id=UID, status="ACTIVE", role="EMPLOYEE", dept_code=" FIN ",
                                extra_depts=[], active_pack="it_service", snapshot_at=NOW),
    AuthContext.model_construct(principal_type="user", user_id=UID, status="ACTIVE", role="EMPLOYEE", dept_code=123,
                                extra_depts=[], active_pack="it_service", snapshot_at=NOW),
    AuthContext.model_construct(principal_type="anonymous", user_id=UID, status=None, role=None, dept_code=None,
                                extra_depts=[], active_pack="it_service", snapshot_at=NOW),
])
def test_malformed_context_fails_with_503_before_reading_departments(ctx):
    class PoisonDepartments:
        @property
        def ojt_questions(self):
            raise AssertionError("컨텍스트 검증 전에 부서 자료를 읽음")

    async def resolver(_request: Request):
        return ctx

    app = _app(resolver, direct_override=True, include_snapshot=False)
    app.state.settings_snapshot = settings_snapshot(qa_departments=PoisonDepartments())
    res = request(app, "GET", URL)
    assert res.status_code == 503
    assert res.headers["Cache-Control"] == "no-store"
    err = res.json()["error"]
    assert err["code"] == "SERVICE_UNAVAILABLE" and err["trace_id"].startswith("ojt-")


def test_missing_qa_departments_state_returns_503_for_department_lookup():
    async def resolver(_request):
        return _user(dept_code="FIN")

    app = _app(resolver, ojt_map=None)
    res = request(app, "GET", URL)
    assert res.status_code == 503
    assert res.json()["error"]["code"] == "SERVICE_UNAVAILABLE"
    assert res.json()["error"]["trace_id"].startswith("ojt-")
