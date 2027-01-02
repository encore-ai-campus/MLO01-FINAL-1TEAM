"""두 앱(APP · PIPE)의 모든 주소가 호출 한도를 세는지 안 세는지(인증 비활성 · LOCAL · LOCAL+계정 관리 세 구성).
새 주소를 만들면 해당 앱의 목록 가운데 하나에 적어야 함(호출 한도 정책: 여섯 기능만 세고, 관리 화면의 목록 · 상세, 업로드 진행, LOCAL 인증 · 계정 관리는 뺌).
참고: enrollment_routes(`/api/v1/auth/applications/password-setup/{verify,complete}`)는 기본 rag_api 앱에 붙지 않고 별도 호스트 진입점(enrollment_entry)에서만 설치됨."""
import asyncio
import re
from collections import Counter
from contextlib import asynccontextmanager
from uuid import uuid4

import pytest
from fastapi.routing import iter_route_contexts
from integration_common import keep_process_dictionary  # noqa: F401 (저절로 도는 fixture)
from test_company_roles import server_apps
from test_company_view_rules import UPLOAD, WORDS, file_of

from rag_api import main as api_main
from rag_api.auth import setup as local_auth
from rag_api.auth.login import COOKIE
from rag_shared.auth_context import get_auth_context, install_auth_resolver
from rag_shared.rate_accounting import Decision
from rag_shared.rate_limits import Subject

# APP 세는 주소 → (기능, 세는 자리까지 가는 요청)
APP_COUNTED = {
    "POST /api/v1/search/documents": ("search", {"json": {"query": WORDS}}),
    "GET /api/v1/laws": ("search", {"params": {"q": "휴가"}}),
    "POST /api/v1/search/archive": ("archive", {"json": {"query": WORDS}}),
    "POST /api/v1/qa/answers": ("qa", {"json": {"question": WORDS}}),
    "POST /api/v1/feedback": ("feedback", {"json": {"feedback_type": "like", "question": WORDS}}),
    "GET /api/v1/documents/{doc_id}": ("document", {}),
    "GET /api/v1/documents/{doc_id}/compare": ("document", {"params": {"doc_version": "v1.0"}}),
    "GET /api/v1/laws/{law_id}": ("document", {}),
    "GET /admin/v1/documents/{doc_id}/versions/{version_id}/markdown": ("document", {}),
    "POST /api/v1/capture/text": ("qa", {"content": b"", "headers": {"content-type": "image/png"}}),
}
# PIPE 세는 주소 → (기능, 세는 자리까지 가는 요청)
PIPE_COUNTED = {
    f"GET {UPLOAD}/{{doc_id}}/versions/{{version_id}}/original": ("document", {}),
    f"POST {UPLOAD}": ("upload", {"data": {"mode": "new_version", "doc_id": "V-LGL-A"}, "files": {"file": ("a.md", file_of("V-LGL-A").encode())}}),
}
# APP 세지 않는 주소(기본: 인증 비활성). 운영(상태 · 지표), 화면의 메뉴 · 추천 질문, 관리 화면(목록 · 상세 · 고치기)
APP_NOT_COUNTED = """
GET /health
GET /metrics
GET /api/v1/ojt/questions
GET /api/v1/ui/context
GET /admin/v1/accounts
PUT /admin/v1/accounts/{user_id}/access-end-date
POST /admin/v1/accounts/{user_id}/deactivate
POST /admin/v1/accounts/{user_id}/dept-grants
POST /admin/v1/accounts/{user_id}/dept-grants/{grant_id}/revoke
PATCH /admin/v1/accounts/{user_id}/extra-depts
POST /admin/v1/accounts/{user_id}/reactivate
PUT /admin/v1/accounts/{user_id}/role
GET /admin/v1/audit-logs
GET /admin/v1/audit-logs/export
GET /admin/v1/conflicts
POST /admin/v1/conflicts
GET /admin/v1/conflicts/candidates
GET /admin/v1/conflicts/candidates/{task_id}
POST /admin/v1/conflicts/candidates/{task_id}/approve
POST /admin/v1/conflicts/candidates/{task_id}/reject
PATCH /admin/v1/conflicts/{conflict_id}
POST /admin/v1/conflicts/{conflict_id}/confirm
POST /admin/v1/conflicts/{conflict_id}/revoke
GET /admin/v1/departments
POST /admin/v1/departments
PATCH /admin/v1/departments/{dept_code}
PUT /admin/v1/departments/{dept_code}/ojt-questions
GET /admin/v1/documents
GET /admin/v1/documents/restore-jobs/{job_id}
GET /admin/v1/documents/{doc_id}
POST /admin/v1/documents/{doc_id}/abandon
PATCH /admin/v1/documents/{doc_id}/acl
POST /admin/v1/documents/{doc_id}/acl/rollback
PUT /admin/v1/documents/{doc_id}/discoverable
POST /admin/v1/documents/{doc_id}/expire
POST /admin/v1/documents/{doc_id}/extend
POST /admin/v1/documents/{doc_id}/reactivate
POST /admin/v1/documents/{doc_id}/rollback
POST /admin/v1/documents/{doc_id}/unpublish
POST /admin/v1/documents/{doc_id}/verify
POST /admin/v1/documents/{doc_id}/versions/{version_id}/approve
GET /admin/v1/documents/{doc_id}/versions/{version_id}/diff
POST /admin/v1/documents/{doc_id}/versions/{version_id}/reject
GET /admin/v1/feedback
GET /admin/v1/feedback/golden-candidates/export
GET /admin/v1/feedback/{feedback_id}
PATCH /admin/v1/feedback/{feedback_id}
PUT /admin/v1/ojt/public-questions
GET /admin/v1/ojt/questions
GET /admin/v1/ontology/candidates
GET /admin/v1/ontology/candidates/{task_id}
POST /admin/v1/ontology/candidates/{task_id}/approve
POST /admin/v1/ontology/candidates/{task_id}/reject
GET /admin/v1/ontology/concepts
POST /admin/v1/ontology/concepts
PATCH /admin/v1/ontology/concepts/{concept_id}
POST /admin/v1/ontology/concepts/{concept_id}/revoke
GET /admin/v1/ontology/relation-types
POST /admin/v1/ontology/relation-types
PATCH /admin/v1/ontology/relation-types/{relation_type}
GET /admin/v1/ontology/relations
POST /admin/v1/ontology/relations/{assertion_id}/restore
POST /admin/v1/ontology/relations/{assertion_id}/revoke
POST /admin/v1/ontology/requests
GET /admin/v1/ontology/requests/concepts
GET /admin/v1/ontology/requests/mine
GET /admin/v1/ontology/unregistered-terms
GET /admin/v1/packs
PUT /admin/v1/packs/active
POST /admin/v1/packs/reauth
GET /admin/v1/review-tasks
GET /admin/v1/review-tasks/{task_id}
POST /admin/v1/review-tasks/{task_id}/decision
GET /admin/v1/settings/policies
PUT /admin/v1/settings/policies/{key}
""".split("\n")[1:-1]
# PIPE 세지 않는 주소. 운영(상태 · 지표 · 두 앱 사이), 업로드 진행
PIPE_NOT_COUNTED = [
    "GET /healthz",
    "GET /metrics",
    "POST /internal/v1/settings/sync",
    "GET /admin/v1/ingestion/uploads/{job_id}",
    "GET /admin/v1/ingestion/uploads/{job_id}/events",
]
# LOCAL 인증 활성 시 APP에 붙는 조건부 주소 4개(공용 api_rate 제외):
# - POST /api/v1/auth/login: LOCAL 전용 로그인 실패 · IP 한도(upmutok_auth.login_failure / ip_limit) 사용
# - POST /api/v1/auth/applications/status: LOCAL 전용 실패 · IP 한도 사용
# - GET /api/v1/auth/me: 세션 조회, 공용 api_rate 제외
# - POST /api/v1/auth/logout: 세션 로그아웃, 공용 api_rate 제외
LOCAL_NOT_COUNTED = [
    "POST /api/v1/auth/login",
    "POST /api/v1/auth/applications/status",
    "GET /api/v1/auth/me",
    "POST /api/v1/auth/logout",
]
# LOCAL + AUTH_ACCOUNT_DATABASE_URL 활성 시 APP에 추가로 붙는 계정 관리 주소 3개(공용 api_rate 제외)
ACCOUNT_OPS_NOT_COUNTED = [
    "GET /api/v1/auth/applications",
    "POST /api/v1/auth/applications",
    "POST /api/v1/auth/applications/{user_id}/approve",
]

_AUTH_ENV_KEYS = (
    "AUTH_MODE",
    "AUTH_REQUIRED",
    "AUTH_PUBLIC_ORIGIN",
    "AUTH_HMAC_KEY",
    "AUTH_DATABASE_URL",
    "AUTH_ACCOUNT_DATABASE_URL",
    "AUTH_ACCOUNT_WRITES_ENABLED",
)
_LOCAL_ORIGIN = "https://auth.example.invalid"
_LOCAL_ENV = {
    "AUTH_MODE": "local",
    "AUTH_PUBLIC_ORIGIN": _LOCAL_ORIGIN,
    "AUTH_HMAC_KEY": "k" * 32,
    "AUTH_DATABASE_URL": "postgresql://rag_auth@localhost/auth",
}
_ACCOUNT_OPS_ENV = {
    **_LOCAL_ENV,
    "AUTH_ACCOUNT_DATABASE_URL": "postgresql://rag_account_ops@localhost/auth",
    "AUTH_ACCOUNT_WRITES_ENABLED": "true",
}
_STUB_UID = "00000000-0000-0000-0000-000000000001"
_LOCAL_PROBES = {
    "POST /api/v1/auth/login": {"headers": {"origin": _LOCAL_ORIGIN}, "json": {"identifier": "u", "password": "p"}},
    "POST /api/v1/auth/applications/status": {"headers": {"origin": _LOCAL_ORIGIN}, "json": {"identifier": "u", "password": "p"}},
    "GET /api/v1/auth/me": {"headers": {"cookie": f"{COOKIE}=admin"}},
    "POST /api/v1/auth/logout": {"headers": {"origin": _LOCAL_ORIGIN, "cookie": f"{COOKIE}=admin"}},
    "GET /api/v1/auth/applications": {"headers": {"cookie": f"{COOKIE}=admin"}},
    "POST /api/v1/auth/applications": {
        "headers": {"origin": _LOCAL_ORIGIN, "cookie": f"{COOKIE}=dept_manager"},
        "json": {"identifier": "new.user", "name": "홍길동"},
    },
    "POST /api/v1/auth/applications/{user_id}/approve": {
        "headers": {"origin": _LOCAL_ORIGIN, "cookie": f"{COOKIE}=admin"},
        "json": {"dept_code": "FIN", "role": "employee"},
    },
}


class _Full:
    """한도를 다 쓴 사람: 세는 주소는 모두 429."""

    def __init__(self) -> None:
        self.seen: Counter[str] = Counter()

    async def consume(self, feature, ctx, host):
        self.seen[feature] += 1
        return Decision(retry_at=2_000_000_000.0, retry_after=1), Subject("user", "manager", str(ctx.user_id))

    async def check_invalid_upload_context(self, ctx):
        pass


class _StubLogin:
    """LOCAL DB 역할 없이도 인증 · 계정 관리 라우트가 본문까지 실행되어 공용 한도를 부르지 않는지 확인하는 대역."""

    async def verify(self, identifier, password, host, **kw):
        return {"status": "pending"} if kw.get("application") else "stub-session-token"

    async def session(self, token, *, observe=False):
        if token not in ("admin", "dept_manager"):
            return None
        return {"user_id": _STUB_UID, "role": token, "dept_code": "COMMON", "extra_depts": []}

    async def logout(self, token):
        return None


class _StubAccountPool:
    async def fetchval(self, statement, *args):
        return "[]" if "pending(" in statement else '{"ok": true}'


@asynccontextmanager
async def _stub_local_lifespan(app):
    app.state.login_service = _StubLogin()
    if hasattr(app.state, "account_database_url"):
        app.state.account_pool = _StubAccountPool()
    yield


def routes_of(app) -> list[tuple[str, str]]:
    """명세에서 감춘 주소까지. Swagger 화면은 뺌."""
    return [(method, route.path) for route in iter_route_contexts(app.routes) if "HEAD" not in route.methods for method in sorted(route.methods)]


def _configure_auth(monkeypatch, extra_env: dict[str, str]) -> None:
    for key in _AUTH_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    for key, value in extra_env.items():
        monkeypatch.setenv(key, value)
    if not extra_env:
        return
    real_create_app = api_main.create_app

    def create_local_app(*, auth_resolver=None, **kw):
        app = real_create_app(auth_resolver=None, **kw)
        if auth_resolver is not None:
            app.dependency_overrides.pop(get_auth_context, None)
            install_auth_resolver(app, auth_resolver)
        return app

    monkeypatch.setattr(api_main, "create_app", create_local_app)
    monkeypatch.setattr(local_auth, "lifespan", _stub_local_lifespan)


async def _probe_route(ask, route: tuple[str, str], counted: dict, limiter: _Full) -> tuple[str | None, int]:
    method, path = route
    key = f"{method} {path}"
    limiter.seen.clear()
    ask.cookies.clear()
    default_sent = _LOCAL_PROBES.get(key, {} if method == "GET" else {"json": {}})
    _, sent = counted.get(key, (None, default_sent))
    url = re.sub(r"\{(\w+)[^}]*\}", lambda name: "V-HUB-D" if name[1] == "doc_id" else str(uuid4()), path)
    headers = {"x-actor": "company_admin"} | sent.get("headers", {})
    r = await ask.request(method, url, headers=headers, **{k: v for k, v in sent.items() if k != "headers"})
    assert (r.status_code == 429) == bool(limiter.seen), (method, path, r.status_code)
    return next(iter(limiter.seen), None), r.status_code


async def _probe_app(ask, counted: dict) -> tuple[dict[str, str | None], dict[str, int]]:
    limiter = _Full()
    app = ask._transport.app
    app.state.rate_limiter = limiter
    app.state.text_reader = object()  # 글자 읽기 서버가 있어야 캡처의 주소가 열림. 부르기 전에 막힘
    try:
        found, statuses = {}, {}
        for route in routes_of(app):
            key = f"{route[0]} {route[1]}"
            found[key], statuses[key] = await _probe_route(ask, route, counted, limiter)
        return found, statuses
    finally:
        app.state.text_reader = None  # 앱이 끝날 때 닫지 않게


def _assert_routes(found: dict[str, str | None], counted: dict, not_counted: list[str]) -> None:
    assert {route: feature for route, feature in found.items() if feature} == {route: feature for route, (feature, _) in counted.items()}
    assert sorted(route for route, feature in found.items() if feature is None) == sorted(not_counted)  # 새 주소면 세는지 정해 위의 목록에


@pytest.mark.parametrize(
    "extra_env, extra_not_counted",
    [
        ({}, []),
        (_LOCAL_ENV, LOCAL_NOT_COUNTED),
        (_ACCOUNT_OPS_ENV, LOCAL_NOT_COUNTED + ACCOUNT_OPS_NOT_COUNTED),
    ],
    ids=["auth_disabled", "local_auth", "local_auth_and_account_ops"],
)
def test_every_address_is_known_to_be_counted_or_not(monkeypatch, extra_env, extra_not_counted):
    _configure_auth(monkeypatch, extra_env)

    async def run():
        async with server_apps(monkeypatch) as (_, client, intake):
            app_found, app_statuses = await _probe_app(client, APP_COUNTED)
            pipe_found, _ = await _probe_app(intake, PIPE_COUNTED)
        _assert_routes(app_found, APP_COUNTED, APP_NOT_COUNTED + extra_not_counted)
        _assert_routes(pipe_found, PIPE_COUNTED, PIPE_NOT_COUNTED)
        assert {route: app_statuses[route] for route in extra_not_counted if not (200 <= app_statuses[route] < 300)} == {}

    asyncio.run(run())
