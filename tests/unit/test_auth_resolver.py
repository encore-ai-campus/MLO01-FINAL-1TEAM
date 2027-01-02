"""공용 인증 접점을 두 앱의 기존 의존성과 라우트에서 확인합니다."""
import json
import logging
from datetime import timedelta, timezone, tzinfo
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from asgi_client import post, request
from fakes import records_saved
from fastapi import HTTPException

from rag_api.auth import context
from rag_api.documents import service as documents
from rag_api.main import create_app
from rag_shared.auth_context import AuthContext, get_auth_context, install_auth_resolver
from rag_shared.errors import ApiError
from rag_shared.logs import JsonFormatter
from rag_shared.tokenize import load_dictionary
from test_documents import HEAD, Engine, Pool, version
from test_ingestion import DOC, URL, make_app, upload, who
from test_qa import CASE_STATUS, DEPTS, QA_DEPTS, RULES, FakeEngine

pytestmark = pytest.mark.usefixtures("open_accounts")

QA = "/api/v1/qa/answers"
NEW_DOC = DOC.replace("IT-FIN-008", "IT-FIN-010")


def api_app(resolver):
    app = create_app(auth_resolver=resolver)
    app.state.active_pack = "it_service"
    return app


def assert_error(response, status, code):
    assert response.status_code == status
    assert response.headers["content-type"] == "application/json"
    assert response.headers["cache-control"] == "no-store"
    assert response.headers.get("www-authenticate") == ("Bearer" if status == 401 else None)
    assert response.json()["error"]["code"] == code


@pytest.mark.parametrize("legacy", [False, True])
def test_existing_override_is_a_configuration_error(legacy):
    app = create_app()
    assert context.get_auth_context is get_auth_context

    async def resolver(request):
        return who()

    if legacy:
        app.dependency_overrides[get_auth_context] = resolver
    else:
        install_auth_resolver(app, resolver)
    previous = app.dependency_overrides[get_auth_context]

    with pytest.raises(RuntimeError, match="get_auth_context already has"):
        install_auth_resolver(app, resolver)
    assert app.dependency_overrides[get_auth_context] is previous


def test_local_auth_and_explicit_resolver_is_a_configuration_error(monkeypatch):
    monkeypatch.setenv("AUTH_MODE", "local")
    monkeypatch.setenv("AUTH_PUBLIC_ORIGIN", "https://work.example")
    monkeypatch.setenv("AUTH_DATABASE_URL", "postgresql://rag_auth@localhost/auth")
    monkeypatch.setenv("AUTH_HMAC_KEY", "x" * 32)

    async def resolver(request):
        return who()

    with pytest.raises(RuntimeError, match="get_auth_context already has"):
        create_app(auth_resolver=resolver)


@pytest.mark.parametrize("status, code", [(401, "UNAUTHENTICATED"), (403, "ACCOUNT_INACTIVE"),
                                         (503, "SERVICE_UNAVAILABLE")])
def test_resolver_api_error_passes_through_both_apps(status, code):
    async def resolver(request):
        raise ApiError(status, code, "시험용 인증 응답", headers={"X-Auth-Fixture": "preserved"})

    pipe = make_app(auth_resolver=resolver)
    for response in (post(api_app(resolver), QA, {"question": "정산"}),
                     upload(pipe, NEW_DOC), request(pipe, "GET", f"{URL}/unused/events")):
        assert_error(response, status, code)
        assert response.json()["error"]["message"] == "시험용 인증 응답"
        assert response.headers["x-auth-fixture"] == "preserved"
    assert not (pipe.state.intake.jobs or pipe.state.intake.reserved or pipe.state.intake.denied)


@pytest.mark.parametrize("failure", [RuntimeError("synthetic auth diagnostic"),
                                     httpx.ConnectError("synthetic auth diagnostic"),  # 연결 오류지만 OSError 아님
                                     HTTPException(500, "synthetic auth diagnostic")],  # 5xx 는 detail 글을 내지 않고 503
                         ids=["runtime", "connect", "http-500"])
def test_provider_failure_is_503_and_the_cause_is_logged_with_the_response_trace(failure, caplog):
    async def resolver(request):
        raise failure

    pipe = make_app(auth_resolver=resolver)
    with caplog.at_level(logging.ERROR, logger="rag_shared.errors"):
        replies = [post(api_app(resolver), QA, {"question": "정산"}), upload(pipe, NEW_DOC),
                   request(pipe, "GET", f"{URL}/unused/events")]
    for reply in replies:
        assert_error(reply, 503, "SERVICE_UNAVAILABLE")
        assert "diagnostic" not in reply.text
    assert [(rec.trace_id, rec.code, rec.exc_info[1]) for rec in caplog.records] == [
        (reply.json()["error"]["trace_id"], type(failure).__name__, failure) for reply in replies]
    assert not any("diagnostic" in JsonFormatter("test").format(rec) for rec in caplog.records)  # 운영 로그 줄에도 원인 글(detail) 없음
    assert not (pipe.state.intake.jobs or pipe.state.intake.reserved or pipe.state.intake.denied)


@pytest.mark.parametrize("make_result, why", [
    pytest.param(None, "활성 팩이 정해지지 않음", id="app-pack"),
    pytest.param(lambda: who().model_dump(), "인증 제공자 응답이 AuthContext 가 아니거나 모르는 키가 있음", id="shape"),
    pytest.param(lambda: who().model_copy(update={"active_pack": "ecommerce"}), "인증 제공자 응답의 팩이 활성 팩과 다름", id="pack"),
    pytest.param(lambda: who().model_copy(update={"user_id": None}), "사용자 응답에 user_id · status · (승인 계정의) role 이 빠짐",
                 id="user-subject"),
    pytest.param(lambda: who(extra=("HR",)), "시스템 관리자에게 겸직 부서가 있음", id="admin-extra-depts"),
    pytest.param(lambda: who(status="PENDING", extra=("HR",)), "시스템 관리자에게 겸직 부서가 있음", id="pending-admin-extra-depts"),
    pytest.param(lambda: AuthContext(principal_type="system", active_pack="it_service", snapshot_at=who().snapshot_at, dept_code="FIN"),
                 "사용자가 아닌 응답에 사용자 값이 있음", id="non-user-subject"),
])
def test_check_failures_are_503_and_log_a_fixed_reason_without_values(make_result, why, caplog):
    async def resolver(request):
        return make_result()

    api, pipe = api_app(resolver), make_app(auth_resolver=resolver)
    if make_result is None:
        del api.state.active_pack, pipe.state.active_pack
    with caplog.at_level(logging.ERROR, logger="rag_shared.errors"):
        replies = [post(api, QA, {"question": "정산"}), upload(pipe, NEW_DOC)]
    for reply in replies:
        assert_error(reply, 503, "SERVICE_UNAVAILABLE")
    # 운영 로그 형식 그대로: 고정 문구만, 값(user_id · 팩 · 부서)과 위치 없음
    lines = [json.loads(JsonFormatter("test").format(rec)) for rec in caplog.records]
    assert [{k: v for k, v in line.items() if k != "ts"} for line in lines] == [
        {"level": "error", "app": "test", "logger": "rag_shared.errors", "msg": f"요청을 처리하지 못함: {why}",
         "event": "request.error", "trace_id": reply.json()["error"]["trace_id"], "code": "CheckFailed",
         "exc": {"type": "CheckFailed", "at": []}} for reply in replies]


@pytest.mark.parametrize("person", [who(), who("DEPT_MANAGER", extra=("HR",)), who("EMPLOYEE", extra=("HR",))],
                         ids=["admin", "manager-extra-depts", "employee-extra-depts"])
def test_only_an_administrator_is_refused_for_additional_departments(person):
    async def resolver(request):
        return person

    pipe = make_app(auth_resolver=resolver)
    assert request(pipe, "GET", f"{URL}/unused").status_code == 404  # 경계를 지나 없는 작업까지 감
    assert request(api_app(resolver), "GET", "/api/v1/ui/context").status_code != 503


def test_provider_http_exception_keeps_its_status():
    async def resolver(request):  # FastAPI 인증 도구(HTTPBearer 등)가 내는 모양
        raise HTTPException(401, "Not authenticated")

    pipe = make_app(auth_resolver=resolver)
    for reply in (post(api_app(resolver), QA, {"question": "정산"}), upload(pipe, NEW_DOC)):
        assert_error(reply, 401, "UNAUTHENTICATED")  # 화면이 로그인으로 보내는 code · WWW-Authenticate: Bearer(묶음 C 계획 8절)


@pytest.mark.parametrize("account_status, code", [("PENDING", "ACCOUNT_PENDING"),
                                                 ("REVISION_REQ", "ACCOUNT_PENDING"),
                                                 ("REJECTED", "ACCOUNT_REJECTED")])
def test_unapproved_session_is_still_decided_by_each_service(account_status, code):
    async def resolver(request):
        return who(role=None, status=account_status)

    pipe = make_app(auth_resolver=resolver)
    assert_error(post(api_app(resolver), QA, {"question": ""}), 403, code)
    assert_error(upload(pipe, NEW_DOC), 403, code)
    assert_error(request(pipe, "GET", f"{URL}/unused/events"), 403, code)


class MissingOffset(tzinfo):
    def utcoffset(self, value):
        return None


def mutated_departments():
    actor = who()
    actor.extra_depts.append(123)
    return actor


@pytest.mark.parametrize("make_result", [
    pytest.param(lambda: AuthContext(**(vars(who()) | {"user_id": "synthetic-invalid-id"})), id="constructor"),
    pytest.param(lambda: who().model_dump(), id="return-mapping"),
    pytest.param(lambda: AuthContext.model_construct(), id="missing-required-fields"),
    pytest.param(lambda: who().model_copy(update={"principal_type": "unknown"}), id="principal"),
    pytest.param(lambda: who().model_copy(update={"status": "INACTIVE"}), id="status-enum"),
    pytest.param(lambda: who().model_copy(update={"role": "owner"}), id="role-lower-case"),
    pytest.param(lambda: who().model_copy(update={"role": "SYSTEM"}), id="role-of-the-system-token"),
    pytest.param(lambda: who().model_copy(update={"role": "X"}), id="role-too-short"),
    pytest.param(lambda: who().model_copy(update={"role": "A" * 33}), id="role-too-long"),
    pytest.param(lambda: who().model_copy(update={"role": "ADMIN\n"}), id="role-line-break"),
    pytest.param(lambda: who().model_copy(update={"user_id": "synthetic-invalid-id"}), id="uuid"),
    pytest.param(lambda: who().model_copy(update={"user_id": str(who().user_id)}), id="uuid-type"),
    pytest.param(lambda: who().model_copy(update={"user_id": None}), id="missing-user-id"),
    pytest.param(lambda: who().model_copy(update={"status": None}), id="missing-status"),
    pytest.param(lambda: who().model_copy(update={"role": None}), id="missing-active-role"),
    pytest.param(lambda: who().model_copy(update={"dept_code": 123}), id="department-type"),
    pytest.param(mutated_departments, id="mutated-extra-departments"),
    pytest.param(lambda: who().model_copy(update={"extra_field": True}), id="unexpected-field"),
    pytest.param(lambda: who().model_copy(update={"active_pack": "ecommerce"}), id="different-pack"),
    pytest.param(lambda: who().model_copy(update={"snapshot_at": who().snapshot_at.replace(tzinfo=None)}), id="naive-snapshot"),
    pytest.param(lambda: who().model_copy(update={"snapshot_at": who().snapshot_at.replace(tzinfo=MissingOffset())}),
                 id="missing-utc-offset"),
])
def test_invalid_results_stop_before_qa_or_intake(make_result, monkeypatch):
    async def resolver(request):
        return make_result()

    pipe = make_app(auth_resolver=resolver)
    intake = pipe.state.intake
    for name in ("reserve", "record_intake", "get", "acl_denied"):
        monkeypatch.setattr(intake, name, AsyncMock(side_effect=AssertionError(name)))
    for response in (post(api_app(resolver), QA, {"question": "정산"}),
                     upload(pipe, NEW_DOC), request(pipe, "GET", f"{URL}/unused"),
                     request(pipe, "GET", f"{URL}/unused/events")):
        assert_error(response, 503, "SERVICE_UNAVAILABLE")
        assert "synthetic-invalid-id" not in response.text
    for name in ("reserve", "record_intake", "get", "acl_denied"):
        getattr(intake, name).assert_not_called()
    assert not (intake.jobs or intake.reserved or intake.abandoned or intake.denied)


def test_nonawaitable_provider_result_is_503():
    assert_error(post(api_app(lambda request: who()), QA, {"question": "정산"}), 503, "SERVICE_UNAVAILABLE")


@pytest.mark.parametrize("pack", [None, "", " \t", 123], ids=["missing", "empty", "blank", "non-string"])
def test_invalid_app_pack_stops_before_provider(pack):
    resolver = AsyncMock(return_value=who())
    api, pipe = api_app(resolver), make_app(auth_resolver=resolver)
    for app in (api, pipe):
        if pack is None:
            del app.state.active_pack
        else:
            app.state.active_pack = pack
    for response in (post(api, QA, {"question": "정산"}),
                     upload(pipe, NEW_DOC), request(pipe, "GET", f"{URL}/unused"),
                     request(pipe, "GET", f"{URL}/unused/events")):
        assert_error(response, 503, "SERVICE_UNAVAILABLE")
    resolver.assert_not_called()


@pytest.mark.parametrize("principal", ["anonymous", "system"])
@pytest.mark.parametrize("user_fields", [
    pytest.param({}, id="clean"),
    pytest.param({"user_id": who().user_id}, id="user-id"),
    pytest.param({"status": "ACTIVE"}, id="status"),
    pytest.param({"role": "ADMIN"}, id="role"),
    pytest.param({"dept_code": "FIN"}, id="department"),
    pytest.param({"extra_depts": ["FIN"]}, id="extra-depts"),
])
def test_non_user_document_access_rejects_mixed_identity(principal, user_fields, monkeypatch):
    async def resolver(request):
        return AuthContext(principal_type=principal, active_pack="it_service",
                           snapshot_at=who().snapshot_at, **user_fields)

    app = api_app(resolver)
    current = version("v1.0", True, allowed="PUBLIC", level="D")
    pool = Pool([current], {current["version_id"]: {"raw_markdown": HEAD.format("PUBLIC") + "공개 본문"}})
    app.state.engine, app.state.pool = Engine(), pool
    app.state.departments, app.state.rules = DEPTS, RULES
    audit = Mock()
    monkeypatch.setattr(documents, "audit_later", audit)
    reply = request(app, "GET", "/api/v1/documents/D")
    if user_fields:
        assert_error(reply, 503, "SERVICE_UNAVAILABLE")
        assert pool.sqls == []
        audit.assert_not_called()
    else:
        assert reply.status_code == 200
        audit.assert_called_once()
        assert audit.call_args.args[2] is None and audit.call_args.kwargs["action"] == "doc_view"
        allowed = ["PUBLIC"] if principal == "anonymous" else ["PUBLIC", "ALL_EMP"]
        assert allowed in pool.args[0]


def test_same_resolver_connects_both_apps_and_preserves_job_ownership(monkeypatch):
    records_saved(monkeypatch)
    load_dictionary([], "v1.0")
    actor = who("DEPT_MANAGER")
    actor.snapshot_at = actor.snapshot_at.astimezone(timezone(timedelta(hours=9)))
    seen = []

    async def resolver(request):
        seen.append(request.app)
        return actor

    api, pipe = api_app(resolver), make_app(auth_resolver=resolver)
    api.state.engine, api.state.llm, api.state.pool = FakeEngine(), None, None
    api.state.rules, api.state.departments, api.state.qa_departments = RULES, DEPTS, QA_DEPTS
    reply = post(api, QA, {"question": CASE_STATUS[0]})
    assert reply.status_code == 200 and reply.json()["result"] == "insufficient_evidence"
    put_calls = []
    accepted = upload(pipe, NEW_DOC, stored=put_calls)
    assert accepted.status_code == 202
    body = accepted.json()
    status_url, events_url = body["status_url"], body["events_url"]
    job = pipe.state.intake.jobs[body["job_id"]]
    assert job.uploader == put_calls[0]["reservation"].uploaded_by == str(actor.user_id)
    assert request(pipe, "GET", status_url).json()["status"] == "accepted"
    job.status = "published"
    view = request(pipe, "GET", status_url).json()
    stream = request(pipe, "GET", events_url)
    assert stream.status_code == 200 and stream.headers["content-type"].startswith("text/event-stream")
    assert json.loads(next(line[5:] for line in stream.text.splitlines() if line.startswith("data:"))) == view
    assert view["job_id"] == body["job_id"] and view["status"] == "published"

    actor = who("DEPT_MANAGER", n=2)
    assert_error(request(pipe, "GET", status_url), 404, "NOT_FOUND")
    assert_error(request(pipe, "GET", events_url), 404, "NOT_FOUND")
    assert seen[0] is api and all(app is pipe for app in seen[1:])
