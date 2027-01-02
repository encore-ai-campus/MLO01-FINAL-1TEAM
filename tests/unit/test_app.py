"""앱 시작·오류 처리·기본 요청자(검색 API 계획 4.1, 인증분리 계획 1.3). DB 없이 가짜 풀로 HTTP 까지.
인증은 이 앱에 없다: 요청자 정보의 기본은 비로그인이고 인증 모듈이 바꿔 끼웁니다(auth/context.py)."""
import asyncio
import dataclasses
import json
import logging
import time
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import asyncpg
import pytest
from asgi_client import post, request
from fakes import tiny_tokenizer_path, tiny_tokenizer_sha256
from fastapi import Request
from integration.integration_accounts import LOGIN
from reading_server import certificate
from test_rules import rules_file

from rag_api import main
from rag_api.auth import context
from rag_api.auth.context import AuthContext
from rag_api.contracts.common import ApiError
from rag_api.main import create_app
from rag_api.settings import departments
from rag_api.settings.snapshot import AppSettingsSnapshot
from rag_api.shared.config import Config
from rag_shared.database_gate import DatabaseCheck
from rag_shared.engine_health import Engines
from rag_shared.logs import JsonFormatter
from rag_shared.server_state import Probe

NOW = datetime.now(UTC)


@pytest.fixture
def app():
    app = create_app()  # lifespan 대신 상태를 직접 둠(ASGITransport 는 lifespan 을 돌리지 않음)
    app.state.cfg = Config(database_url="x")
    app.state.pool, app.state.active_pack, app.state.departments = None, "it_service", {}
    return app


def get_context(app, headers: dict) -> AuthContext:
    scope = {"type": "http", "app": app, "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()]}
    return asyncio.run(context.get_auth_context(Request(scope)))


def user(status="ACTIVE", role="EMPLOYEE", principal="user") -> AuthContext:
    return AuthContext(principal_type=principal, user_id=uuid.UUID(int=1) if principal == "user" else None, status=status if principal == "user" else None,
                       dept_code="FIN", role=role if principal == "user" else None, active_pack="it_service", snapshot_at=NOW)


def test_health_without_a_database_says_only_what_is_down(app):
    """주소 · 계정 · 예외 글은 답에 없음. 앱이 뜨기 전에는 산 것이 없음. 뜬 뒤는 `test_server_state.py`."""
    response = request(app, "GET", "/health")
    assert response.status_code == 503
    assert response.headers["content-type"] == "application/json"
    assert response.json() == {"status": "unavailable", "reason": ["db"]}
    assert response.headers["cache-control"] == "no-store"
    assert "/health" not in app.openapi()["paths"]


# --- 기본 요청자와 require_active(인증 경계 2절) ------------------------------------------------------------------

def test_default_requester_is_always_anonymous(app):
    """인증 모듈이 없으면 어떤 헤더가 와도 비로그인: 정보가 없을 때 더 많이 보이는 일은 없음(인증 경계 1절 조건 2). 요청자 정보는
    클라이언트가 보낸 값으로 채우지 않음."""
    for headers in ({}, {"Authorization": "Bearer abc.def.ghi"}, {"Authorization": "Basic Zm9vOmJhcg=="},
                    {"X-Dept-Code": "HR", "X-Role": "ADMIN", "X-User-Id": str(uuid.UUID(int=2)), "Cookie": "token=x",
                     "X-Test-User": LOGIN["admin"]}):  # 마지막은 본체 DB 시험이 쓰는 헤더: 앱 코드가 읽으면 안 됨
        ctx = get_context(app, headers)
        assert (ctx.principal_type, ctx.user_id, ctx.status, ctx.dept_code, ctx.extra_depts, ctx.role, ctx.active_pack) == (
            "anonymous", None, None, None, [], None, "it_service"), headers


@pytest.mark.parametrize("ctx, code", [
    (user(principal="anonymous"), "UNAUTHENTICATED"), (user(principal="system"), "UNAUTHENTICATED"),
    (user("PENDING"), "ACCOUNT_PENDING"), (user("REVISION_REQ"), "ACCOUNT_PENDING"), (user("REJECTED"), "ACCOUNT_REJECTED")])
def test_require_active_rejects_everything_but_active_users(ctx, code):
    with pytest.raises(ApiError) as e:
        asyncio.run(context.require_active(ctx))
    assert (e.value.http_status, e.value.code) == ((401 if code == "UNAUTHENTICATED" else 403), code)


@pytest.mark.parametrize("role", ["ADMIN", "DEPT_MANAGER", "EMPLOYEE", "NEW_HIRE"])
def test_require_active_passes_active_users_of_any_role(role):
    ctx = user(role=role)
    assert asyncio.run(context.require_active(ctx)) is ctx


def test_qa_route_is_401_without_an_auth_module_and_checks_before_the_body(app):
    """인증 모듈이 없으면 AI 답변은 401(WWW-Authenticate 포함). 본문이 틀려도 계정 확인이 먼저(의존성)."""
    for body in ({"question": "정산"}, {"nothing": 1}, {}):
        r = post(app, "/api/v1/qa/answers", body, headers={"Authorization": "Bearer abc"})
        assert (r.status_code, r.json()["error"]["code"], r.headers["www-authenticate"]) == (401, "UNAUTHENTICATED", "Bearer"), body


@pytest.mark.parametrize("status, code", [("PENDING", "ACCOUNT_PENDING"), ("REVISION_REQ", "ACCOUNT_PENDING"), ("REJECTED", "ACCOUNT_REJECTED")])
def test_override_replaces_the_requester_and_require_active_follows_it(app, status, code):
    """인증 모듈은 get_auth_context 만 바꿔 끼움: 본체의 require_active 가 그 결과를 따라 403(본문이 틀려도 먼저)."""
    app.dependency_overrides[context.get_auth_context] = lambda: user(status)
    r = post(app, "/api/v1/qa/answers", {"nothing": 1})
    assert (r.status_code, r.json()["error"]["code"]) == (403, code) and "www-authenticate" not in r.headers


def test_body_app_has_no_auth_routes_or_overrides(app):
    """본체 앱에는 인증·관리·부서 목록 라우트가 없고 바꿔 끼운 것도 없음(그것은 인증 모듈의 일)."""
    assert app.dependency_overrides == {}
    for method, path in (("POST", "/api/v1/auth/login"), ("GET", "/api/v1/auth/me"), ("POST", "/api/v1/auth/signup"),
                         ("GET", "/api/v1/departments"), ("GET", "/admin/v1/users")):
        assert request(app, method, path).status_code in (404, 405), path


# --- 오류 모양 ----------------------------------------------------------------------------------------------------

def test_error_bodies(app, caplog):
    r = request(app, "POST", "/api/v1/search/documents", json={"query": "보낸-질의-값" * 100})  # 200자 넘음
    err = r.json()["error"]
    assert r.status_code == 422 and set(r.json()) == {"error"} and set(err) == {"code", "message", "trace_id"}
    assert err["code"] == "VALIDATION_FAILED" and err["trace_id"].startswith("srch-") and "보낸-질의-값" not in r.text
    r = request(app, "GET", "/api/v1/nowhere")
    assert (r.status_code, r.json()["error"]["code"]) == (404, "NOT_FOUND")

    @app.get("/api/v1/search/boom")
    async def boom():
        raise RuntimeError("민감한 내부 내용")
    with caplog.at_level(logging.ERROR, logger="rag_api.main"):
        r = request(app, "GET", "/api/v1/search/boom")
    assert r.status_code == 500 and r.json()["error"]["code"] == "INTERNAL_ERROR" and "민감한" not in r.text
    assert any(getattr(rec, "trace_id", None) == r.json()["error"]["trace_id"] and rec.exc_info for rec in caplog.records)


def test_405_has_allow_header(app):
    r = request(app, "PUT", "/api/v1/search/documents")
    assert (r.status_code, r.headers["allow"], r.json()["error"]["code"]) == (405, "POST", "VALIDATION_FAILED")


def test_every_401_has_www_authenticate_and_other_errors_do_not(app):
    assert request(app, "POST", "/api/v1/qa/answers", json={}).headers["www-authenticate"] == "Bearer"
    for r in (request(app, "GET", "/api/v1/nowhere"), request(app, "POST", "/api/v1/search/documents", json={})):
        assert "www-authenticate" not in r.headers


@pytest.mark.parametrize("exc, status", [
    (ConnectionRefusedError("연결 거부 내부 내용"), 503), (TimeoutError(), 503), (asyncpg.CannotConnectNowError("x"), 503),
    (asyncpg.TooManyConnectionsError("x"), 503), (asyncpg.PostgresConnectionError("x"), 503),
    (asyncpg.AdminShutdownError("x"), 503), (asyncpg.CrashShutdownError("x"), 503),
    (asyncpg.UndefinedTableError("x"), 500)])  # SQL 오류는 연결 장애가 아니라 500
def test_db_unavailable_is_503(app, caplog, exc, status):
    class DownPool:
        async def fetchrow(self, sql, *args):
            raise exc
    app.state.pool = DownPool()

    @app.get("/api/v1/search/probe")
    async def probe(request: Request):
        await request.app.state.pool.fetchrow("SELECT 1")
    with caplog.at_level(logging.ERROR, logger="rag_shared.errors"):
        r = request(app, "GET", "/api/v1/search/probe")
    code = {503: "SERVICE_UNAVAILABLE", 500: "INTERNAL_ERROR"}[status]
    assert (r.status_code, r.json()["error"]["code"]) == (status, code) and "내부 내용" not in r.text
    assert any(getattr(rec, "trace_id", None) == r.json()["error"]["trace_id"] for rec in caplog.records)


def test_unhandled_db_error_logs_only_class_sqlstate_constraint(app, caplog):
    secret = "Key (email)=(secret@example.test, $2b$10$abcdefghij) already exists."

    @app.get("/api/v1/search/boom-db")
    async def boom():
        e = asyncpg.UniqueViolationError("duplicate key value violates unique constraint")
        e.detail, e.constraint_name = secret, "users_email_key"
        raise e
    with caplog.at_level(logging.DEBUG):
        r = request(app, "GET", "/api/v1/search/boom-db")
    assert (r.status_code, r.json()["error"]["code"]) == (500, "INTERNAL_ERROR") and "secret" not in r.text
    assert [(x.getMessage(), x.trace_id) for x in caplog.records if x.name == "rag_shared.errors"] == [
        ("처리하지 못한 DB 오류 UniqueViolationError sqlstate=23505 constraint=users_email_key", r.json()["error"]["trace_id"])]
    assert "secret" not in caplog.text and "$2b$" not in caplog.text and all(x.exc_info is None for x in caplog.records)


def test_body_limit_is_64kib_before_anything_else(app):
    """64KiB 넘는 본문은 받는 도중에 끊음(요청자 확인보다 먼저): Content-Length 가 있든 없든(청크)."""
    limit = 64 * 1024
    big = b'{"query": "' + b"a" * limit + b'"}'
    assert request(app, "POST", "/api/v1/qa/answers", content=big, headers={"content-type": "application/json"}).status_code == 413

    async def chunks():
        for i in range(0, len(big), 8192):
            yield big[i:i + 8192]
    assert request(app, "POST", "/api/v1/qa/answers", content=chunks(), headers={"content-type": "application/json"}).status_code == 413


# --- 앱 시작 ------------------------------------------------------------------------------------------------------

def startup_runner(monkeypatch, create_app, *, on_started=None, llm_client=None):
    """lifespan 을 DB·임베딩 서버 없이 돌리는 함수를 만듦. 앱 팩토리(`create_app`)를 받습니다. 설정 환경 변수는 모두 지운 뒤 여기서
    정함(셸 값에 흔들리지 않게).
    `run(**환경 변수)` → 시작한 앱(값이 None 이면 그 변수를 지움). 풀 만들기 인자는 app.state.pool.kwargs, 가짜 풀을 만든 횟수는
    `run.pool_calls`(시작이 DB 에 붙기 전에 멈췄는지 봄)."""
    class Pool:
        def __init__(self, kwargs):
            self.kwargs = kwargs

        async def fetchval(self, sql):
            assert sql == "SELECT to_regclass('api_rate.policy')"
            return None  # 한도를 끈 서버(tests/conftest.py)의 DB에는 표가 없어도 됨

        @asynccontextmanager
        async def acquire(self):
            yield None

        async def close(self):
            pass

    pool_calls = []

    async def create_pool(dsn, **kw):
        pool_calls.append(dsn)
        return Pool(kw)

    async def no_op(*args, **kwargs):
        return {}

    async def no_snapshot(conn, *, current=None):
        if current is not None:
            return current
        return AppSettingsSnapshot(
            active_pack="it_service",
            active_packs_version=1,
            public_ojt_questions=(),
            public_ojt_version=1,
            departments={},
            qa_departments=departments.QADepartments({}, {}),
            fingerprint="unit-fp",
        )

    class FakeLLM:  # 실제 LLM 서버에 닿지 않게(qa 계획 4.2). warm_up_error 를 주면 미리 부르기가 그 예외를 냄
        warm_up_error: Exception | None = None

        def __init__(self, cfg, *, approve=None):
            self.cfg, self.closed, self.warmed = cfg, False, 0

        async def warm_up(self):
            self.warmed += 1
            if FakeLLM.warm_up_error:
                raise FakeLLM.warm_up_error

        async def close(self):
            self.closed = True
    run_llm = FakeLLM

    monkeypatch.setattr(main.asyncpg, "create_pool", create_pool)
    monkeypatch.setattr(main.ontology, "reload_if_changed", no_op)
    monkeypatch.setattr(main, "load_app_snapshot", no_snapshot)
    monkeypatch.setattr(main, "check_readable", no_op)

    async def never_changed(conn, embedder, reference_sha256, at_start=False):  # 모델을 바꾼 적이 없는 DB(test_api_stored_model.py)
        return None
    monkeypatch.setattr(main, "follow_stored_model", never_changed)
    monkeypatch.setattr(main.term_stats, "refresh", no_op)
    monkeypatch.setattr(DatabaseCheck, "__call__", no_op)  # DB 와 엔진은 늘 살아 있음(test_server_state.py)
    monkeypatch.setattr(Engines, "_probe", lambda self, url: Probe(no_op))
    monkeypatch.setattr(main, "LLMClient", llm_client or FakeLLM)
    for f in dataclasses.fields(Config):
        monkeypatch.delenv(f.name.upper(), raising=False)
    monkeypatch.delenv("ACTIVE_PACKS", raising=False)

    def run(**env):
        base = {"DATABASE_URL": "postgresql://unused/x",
                "VECTOR_CHANNEL_ENABLED": "false", "EMBED_BASE_URL": "http://127.0.0.1:1/v1", "EMBED_MODEL": "unused",
                "EMBED_TIMEOUT_S": "0.5", "EMBED_TOKENIZER_PATH": tiny_tokenizer_path(), "EMBED_TOKENIZER_SHA256": tiny_tokenizer_sha256(), "LLM_BASE_URL": "http://127.0.0.1:1/v1", "LLM_MODEL": "unused"}
        for k, v in {**base, **env}.items():
            monkeypatch.delenv(k, raising=False) if v is None else monkeypatch.setenv(k, v)

        async def go():
            app = create_app()
            async with app.router.lifespan_context(app):
                if on_started:
                    await on_started(app)
                app.state.running_tasks = [t.get_coro().__name__ for t in asyncio.all_tasks() if t is not asyncio.current_task()]
                stopping = time.monotonic()
            app.state.stop_s = time.monotonic() - stopping  # 시간 상한이 작업을 대신 취소해 주는 변형을 잡으려고 끝나는 데 걸린 시간을 잼
            app.state.leftover_tasks = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
            return app
        return asyncio.run(asyncio.wait_for(go(), 10))  # 종료 때 작업을 안 취소하는 변형이 멈추지 않고 TimeoutError 로 실패하게
    run.pool_calls, run.llm = pool_calls, run_llm
    return run


@pytest.fixture
def startup(monkeypatch):
    return startup_runner(monkeypatch, create_app)


@pytest.mark.parametrize("env, error", [
    ({"APP_PIPE_SYNC_ORIGIN": "https://pipe.internal"}, ValueError),  # 내부 동기화 3종 중 일부만 설정
    ({"APP_PIPE_SYNC_ORIGIN": "http://pipe.internal", "APP_PIPE_SYNC_CA_FILE": "/ca.pem", "APP_PIPE_SYNC_TOKEN": "tok"}, ValueError),
    ({"LLM_MODEL": None}, ValueError)])  # LLM 주소가 있는데 모델이 없음
def test_app_does_not_start_with_invalid_packs_or_llm_settings(startup, env, error):
    with pytest.raises(error):
        startup(**env)
    assert startup.pool_calls == []  # DB 에 붙기 전에 멈춤: 가짜 풀을 한 번도 만들지 않음


def test_deprecated_active_packs_env_is_ignored_with_one_warning(startup, caplog):
    with caplog.at_level(logging.WARNING, logger="rag_api.main"):
        app = startup(ACTIVE_PACKS="base,benchmark")
    assert app.state.settings_snapshot.active_pack == "it_service"
    events = [r.event for r in caplog.records if getattr(r, "event", "") == "startup.deprecated_env"]
    assert events == ["startup.deprecated_env"]


def test_app_does_not_start_without_the_tokenizer(startup, tmp_path):
    """계약 3.4: 토크나이저가 없으면(경로 없음·빈 값·없는 파일) 900자 추정으로 대신하지 않고 DB 에 붙기 전에 멈춤."""
    for value in (None, "", str(tmp_path / "없음.json")):
        with pytest.raises(FileNotFoundError, match="EMBED_TOKENIZER_PATH"):
            startup(EMBED_TOKENIZER_PATH=value)
    assert startup.pool_calls == []


def test_app_does_not_start_with_another_tokenizer_file(startup):
    """계약 3.4: 파일이 있어도 SHA-256 이 기대값과 다르면(다른 모델·판) DB 에 붙기 전에 멈춤. 기본 기대값은 실제 KURE-v3 판이라 시험용 파일은 안 맞음."""
    for sha in ("0" * 64, None):  # 틀린 값 / 설정하지 않음(기본값 = KURE-v3 revision 5b0494e8 의 해시)
        with pytest.raises(ValueError, match="EMBED_TOKENIZER_SHA256") as e:
            startup(EMBED_TOKENIZER_SHA256=sha)
        assert tiny_tokenizer_path() not in str(e.value) and tiny_tokenizer_sha256()[:8] in str(e.value)  # 글에 경로는 없고 실제 해시 앞 8자
    assert startup.pool_calls == []
    startup()  # 맞는 해시는 시작


def test_app_starts_with_defaults(startup):
    app = startup()
    assert app.state.engine is not None and app.state.archive is not None
    assert app.state.settings_snapshot.active_pack == "it_service"
    assert not hasattr(app.state, "active_pack") and not hasattr(app.state, "departments") and not hasattr(app.state, "qa_departments")
    # 기본값 = asyncpg 기본 풀·연결 제한 5초. DB 시간대 설정과 무관하게 연결은 한국 시각(auth 계획 3.1)
    assert app.state.pool.kwargs == {"min_size": 10, "max_size": 10, "timeout": 5.0, "server_settings": {"timezone": "Asia/Seoul"}}
    assert app.state.rules.groupware_guides[0].guide == "approval"  # 패키지 안 rules.yaml
    assert not hasattr(app.state, "hasher")  # 인증용 작업자는 본체가 만들지 않음


def test_startup_reads_pool_and_rules_settings(startup, tmp_path):
    app = startup(DB_POOL_SIZE="3", DB_CONNECT_TIMEOUT_S="2.5")
    assert app.state.pool.kwargs == {"min_size": 3, "max_size": 3, "timeout": 2.5,
                                     "server_settings": {"timezone": "Asia/Seoul"}}
    ok = rules_file(tmp_path, groupware_guides=[{"words": ["연차"], "guide": "attendance"}])
    assert [g.guide for g in startup(RULES_PATH=str(ok)).state.rules.groupware_guides] == ["attendance"]
    (tmp_path / "bad.yaml").write_text("other: x\n", encoding="utf-8")
    with pytest.raises(ValueError, match="groupware_guides"):  # 빠진 키면 시작하지 않음
        startup(RULES_PATH=str(tmp_path / "bad.yaml"))
    with pytest.raises(ValueError, match="answer_texts"):  # 회사가 고쳐 둔 문구가 남은 옛 파일
        startup(RULES_PATH=str(rules_file(tmp_path, insufficient_message="회사 문구")))


def test_llm_client_from_settings_closed_at_end(startup):
    app = startup()
    assert app.state.llm.cfg.llm_base_url == "http://127.0.0.1:1/v1" and app.state.llm.closed  # 앱이 끝날 때 닫음
    assert app.state.llm.warmed == 1  # 시작 때 한 번 미리 부름(4단계 검토 P2-2)
    assert startup(LLM_BASE_URL=None, LLM_MODEL=None).state.llm is None  # 주소가 비면 LLM 없이(qa 가 대체 응답)


@pytest.mark.parametrize("provider, model, url", [
    ("openai", "gpt-4.1-mini", "https://api.openai.com/v1"),
    ("anthropic", "claude-sonnet-4-5", "https://api.anthropic.com"),
])
def test_official_llm_uses_default_endpoint_without_external_warmup(startup, provider, model, url):
    llm = startup(LLM_PROVIDER=provider, LLM_MODEL=model, LLM_BASE_URL=None, LLM_API_KEY="synthetic").state.llm
    assert llm.cfg.llm_url == url and llm.warmed == 0 and llm.closed


def test_official_key_is_checked_before_database_startup(startup):
    with pytest.raises(ValueError, match="LLM_API_KEY"):
        startup(LLM_PROVIDER="openai", LLM_MODEL="gpt-4.1-mini", LLM_BASE_URL=None)
    assert startup.pool_calls == []


REMOTE_LLM = "http://10.0.0.5:11434/v1"  # 사내 다른 서버의 모델 서버: compatible 이어도 원격 전송


def policy_text(**changes):
    rule = {"provider": "compatible", "origin": "http://10.0.0.5:11434", "purposes": ["qa"], "packs": ["it_service"],
            "grades": ["D"], "fields": ["question", "evidence", "titles", "departments"]}
    return json.dumps({"rules": [rule | changes]})


@pytest.mark.parametrize("url, policy, approver, warned", [
    pytest.param("http://127.0.0.1:1/v1", None, None, None, id="local"),
    pytest.param(REMOTE_LLM, None, None, "unconfigured", id="unconfigured"),
    pytest.param(REMOTE_LLM, None, lambda transfer: False, None, id="unconfigured-other-approver"),
    pytest.param(REMOTE_LLM, "{", None, None, id="invalid"),  # 읽을 때의 qa.transfer_policy_invalid 한 줄뿐
    pytest.param(REMOTE_LLM, policy_text(), None, None, id="loaded-qa-rule"),
    pytest.param(REMOTE_LLM, policy_text(grades=["A"]), None, None, id="loaded-qa-rule-other-grades"),  # 등급은 요청마다
    pytest.param(REMOTE_LLM, policy_text(purposes=["evaluation"]), None, "loaded", id="loaded-evaluation-only"),  # 예시 정책처럼
    pytest.param(REMOTE_LLM, policy_text(packs=["ecommerce"]), None, "loaded", id="loaded-other-pack"),
    pytest.param(REMOTE_LLM, policy_text(origin="http://10.0.0.6:11434"), None, "loaded", id="loaded-other-origin"),
])
def test_startup_warns_once_when_remote_answers_cannot_be_sent(monkeypatch, tmp_path, caplog, url, policy, approver, warned):
    run = startup_runner(monkeypatch, lambda: create_app(llm_approval=approver))
    file = tmp_path / "policy.json"
    if policy is not None:
        file.write_text(policy)
    with caplog.at_level(logging.WARNING):
        run(LLM_BASE_URL=url, LLM_API_KEY="synthetic-llm-secret", LLM_TRANSFER_POLICY_FILE=None if policy is None else str(file))
    events = [r.event for r in caplog.records if getattr(r, "event", "") in ("startup.llm_egress", "qa.transfer_policy_invalid")]
    assert events == (["qa.transfer_policy_invalid"] if policy == "{" else ["startup.llm_egress"] if warned else [])
    # 운영 로그 형식 그대로: 스킴 · 호스트 · 포트 · 공급자 · 정책 상태만(열쇠 · 정책 파일 경로 · 규칙 없음)
    lines = [json.loads(JsonFormatter("rag_api").format(r)) for r in caplog.records if getattr(r, "event", "") == "startup.llm_egress"]
    assert [{k: v for k, v in line.items() if k != "ts"} for line in lines] == ([{
        "level": "warning", "app": "rag_api", "logger": "rag_api.main", "event": "startup.llm_egress", "code": warned,
        "msg": f"원격 LLM 으로 답변을 보낼 허용이 없어 답변은 원문 발췌 대체 응답이 됨: http://10.0.0.5:11434 provider=compatible policy={warned}",
    }] if warned else [])


def test_app_starts_when_llm_warm_up_fails(startup, caplog):
    startup.llm.warm_up_error = ConnectionError("LLM 서버 없음 비밀값")
    try:
        with caplog.at_level(logging.WARNING, logger="rag_api.main"):
            app = startup()  # 미리 부르기가 실패해도 시작함
    finally:
        startup.llm.warm_up_error = None
    assert app.state.engine is not None and app.state.llm.warmed == 1
    assert [(r.getMessage(), r.event, r.code) for r in caplog.records if r.event != "rate_limit.no_table"] == [
        ("LLM 미리 부르기 실패, 그대로 시작: ConnectionError", "startup.warmup", "ConnectionError")]  # 예외 글은 없음


def test_lifespan_runs_and_stops_the_refresh_tasks(startup, monkeypatch, tmp_path):
    monkeypatch.setattr(main, "_embeds_as_promised", lambda *args: True)
    ca, _ = certificate(tmp_path, "company")
    app = startup(VECTOR_CHANNEL_ENABLED="true", LLM_BASE_URL="http://127.0.0.1:2/v1", TEXT_READING_ORIGIN="http://127.0.0.1:1", APP_PIPE_SYNC_ORIGIN="https://127.0.0.1:1",
                  APP_PIPE_SYNC_CA_FILE=ca, APP_PIPE_SYNC_TOKEN="synthetic")
    assert sorted(app.state.running_tasks) == ["_refresh_ontology", "_refresh_settings", "_refresh_term_stats", *["watch"] * 5]  # 뒤의 다섯은 서버의 상태
    states = app.state.servers
    assert set(states) == {"db", "embedding", "llm", "text_reading", "pipe"}
    for caller, name in ((app.state.engine, "embedding"), (app.state.llm, "llm"), (app.state.text_reader, "text_reading"), (app.state.pipe_sync_client, "pipe")):
        assert caller.server is states[name], name  # 서버를 부르는 자리가 그 상태를 읽음
    assert app.state.leftover_tasks == []  # 앱이 끝날 때 취소하고 끝날 때까지 기다림
    assert app.state.stop_s < 2  # 작업을 취소해 두면 바로 끝남(취소를 빼면 아래 시간 상한이 대신 취소할 때까지 걸림)


def test_term_stats_refresh_loop_survives_error(monkeypatch, caplog):
    calls = []
    keyword_index = object()

    async def refresh(index):
        calls.append(index)
        if len(calls) == 1:
            raise OSError("DB 없음")

    async def go():
        task = asyncio.create_task(main._refresh_term_stats(keyword_index, 0.01, 1.0))
        while len(calls) < 2:  # 한 번 실패해도 다음 주기에 다시(못 하면 wait_for 시간 초과)
            await asyncio.sleep(0.005)
        task.cancel()

    monkeypatch.setattr(main.term_stats, "refresh", refresh)
    with caplog.at_level(logging.WARNING, logger="rag_api.main"):
        asyncio.run(asyncio.wait_for(go(), 2))
    assert calls[:2] == [keyword_index, keyword_index]
    first = caplog.records[0]
    assert (first.getMessage(), first.event, first.code) == ("검색 통계 갱신 실패, 다음 주기에 다시: OSError", "term_stats.refresh_failed", "OSError")
    assert "DB 없음" not in first.getMessage()  # 예외 글은 로그에 없음


def test_active_pack():
    assert departments.active_pack("base,it_service") == departments.active_pack(" it_service , base ") == "it_service"
    for bad in ("", "base", "it_service", "base,it_service,ecommerce", "base,benchmark", "base,it_service,benchmark"):
        with pytest.raises(ValueError):
            departments.active_pack(bad)


def test_departments_load_names_parts_and_ojt():
    class Conn:
        async def fetch(self, sql):
            return [{"dept_code": "SLS", "default_name": "영업", "labels": '{"it_service": "B2B영업·마케팅"}', "ojt": '["할인율?"]'},
                    {"dept_code": "OPS", "default_name": "경영운영·총무", "labels": "{}", "ojt": "[]"}]
    names, qa = asyncio.run(departments.load(Conn(), "it_service"))
    assert names == {"SLS": "B2B영업·마케팅", "OPS": "경영운영·총무"}  # 활성 팩 라벨, 없으면 default_name
    assert qa.name_parts == {"SLS": ("B2B영업", "마케팅", "영업"), "OPS": ("경영운영", "총무")}  # 라벨·default_name 조각
    assert qa.ojt_questions == {"SLS": ["할인율?"], "OPS": []}
    assert asyncio.run(departments.load(Conn(), "ecommerce"))[0] == {"SLS": "영업", "OPS": "경영운영·총무"}


def test_app_starts_when_embedding_warm_up_fails(startup, monkeypatch, caplog):
    timeouts = []

    class DownEmbedder:
        def __init__(self, base_url, model, timeout_s, api_key):
            timeouts.append(timeout_s)

        def embed_query(self, text):
            raise ConnectionError("임베딩 서버 없음")

    monkeypatch.setattr(main, "OpenAIEmbeddingClient", DownEmbedder)
    with caplog.at_level(logging.WARNING):
        app = startup(VECTOR_CHANNEL_ENABLED="true")  # 미리 부르기가 실패해도 시작함
    assert app.state.engine is not None
    assert timeouts == [app.state.cfg.embed_warmup_timeout_s] * 2 == [3.0, 3.0]  # 질문은 EMBED_TIMEOUT_S 만 기다리고 요청은 더 둠(모델을 올리는 1초)
    assert [(r.getMessage(), r.event, r.code) for r in caplog.records if r.event != "rate_limit.no_table"] == [
        ("임베딩 서버의 모델을 확인하지 못함: ConnectionError", "startup.embed_unchecked", "ConnectionError")]  # 예외 글("임베딩 서버 없음")은 없음
    timeouts.clear()
    startup(VECTOR_CHANNEL_ENABLED="true", EMBED_WARMUP_TIMEOUT_S="1.5")
    assert timeouts == [1.5, 1.5]
