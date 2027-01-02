import asyncio
from uuid import UUID

import httpx
import pytest
from asgi_client import request
from test_ingestion import DOC, URL, make_app

from rag_pipeline.auth import https_origin
from rag_shared.auth_context import LOCAL_SESSION_COOKIE

pytestmark = pytest.mark.usefixtures("open_accounts")

ORIGIN = "https://web.example.test"
COOKIE = f"{LOCAL_SESSION_COOKIE}={'a' * 43}"
ACCOUNT = {"user_id": str(UUID(int=1)), "dept_code": "FIN", "extra_depts": [], "role": "dept_manager"}


@pytest.fixture
def connect_app():
    app = make_app()
    app.state.auth_public_origin = ORIGIN

    def connect(handler):
        app.state.app_session_client = httpx.AsyncClient(
            base_url="https://app.example.test:8443", transport=httpx.MockTransport(handler))
        return app

    yield connect
    asyncio.run(app.state.app_session_client.aclose())


def test_manager_uses_app_session_for_upload_and_status(connect_app):
    calls = []
    account = ACCOUNT.copy()

    def verify(upstream):
        calls.append(upstream)
        assert upstream.method == "GET"
        assert upstream.url == "https://app.example.test:8443/api/v1/auth/me"
        assert upstream.headers["cookie"] == COOKIE
        for name in ("origin", "x-user-id", "authorization", "x-role"):
            assert name not in upstream.headers
        return httpx.Response(200, json=account)

    app = connect_app(verify)
    accepted = request(app, "POST", URL, headers={"Cookie": COOKIE, "Origin": ORIGIN, "X-Role": "ADMIN",
                                                     "X-Upmutok-Session": "observe"},
                       files={"file": ("doc.md", DOC.replace("IT-FIN-008", "IT-FIN-010"))}, data={"mode": "new"})
    assert accepted.status_code == 202, accepted.text
    assert len(app.state.original_store.stored) == 1
    path = accepted.json()["status_url"]
    assert request(app, "GET", path, headers={"Cookie": COOKIE}).status_code == 200
    account["user_id"] = str(UUID(int=2))
    assert request(app, "GET", path, headers={"Cookie": COOKIE}).status_code == 404
    assert [r.headers.get("X-Upmutok-Session") for r in calls] == [None, "observe", "observe"]


@pytest.mark.parametrize("suffix", ["", "/events"])
def test_status_checks_observe_session_and_reject_expiry(connect_app, suffix):
    calls = []

    def expired(upstream):
        calls.append(upstream.headers.get("X-Upmutok-Session"))
        return httpx.Response(401)

    app = connect_app(expired)
    response = request(app, "GET", f"{URL}/{UUID(int=1)}{suffix}",
                       headers={"Cookie": COOKIE, "X-Upmutok-Session": "renew"})
    assert response.status_code == 401
    assert calls == ["observe"]


def test_credentials_and_csrf_are_checked_before_calling_app(connect_app):
    def reject_unexpected_call(upstream):
        pytest.fail(f"Unexpected APP request to {upstream.url}")

    app = connect_app(reject_unexpected_call)
    assert request(app, "POST", URL, headers={"X-Role": "ADMIN"}).status_code == 401
    assert request(app, "POST", URL, headers={"Cookie": f"{LOCAL_SESSION_COOKIE}=bad"}).status_code == 401
    assert request(app, "POST", URL, headers={"Cookie": COOKIE}).status_code == 403
    denied = request(app, "POST", URL, headers={"Cookie": COOKIE, "Origin": "https://other.example.test"})
    assert denied.json()["error"]["code"] == "INVALID_ORIGIN"


@pytest.mark.parametrize(("reply", "status"), [
    (httpx.Response(401), 401),
    (httpx.Response(200, json={**ACCOUNT, "role": "employee"}), 403),
    (httpx.Response(200, json={**ACCOUNT, "role": "unrecognized"}), 403),  # 회사가 만든 역할일 수 있음. 어느 규칙에도 없으면 아무것도 못 함
    (httpx.Response(200, json={**ACCOUNT, "role": "not a role"}), 503),
    (httpx.Response(200, json={"role": "admin"}), 503),
    (httpx.Response(403, json={"error": {"code": "ACCOUNT_EXPIRED", "message": "m", "trace_id": "t"}}), 403),
    (httpx.Response(403, json={"error": {"code": "ACCOUNT_INACTIVE", "message": "m", "trace_id": "t"}}), 403),
    (httpx.Response(403, json={"error": {"code": "INVALID_ORIGIN", "message": "m", "trace_id": "t"}}), 503),
    (httpx.Response(403, json={"error": "ACCOUNT_EXPIRED"}), 503),
    (httpx.Response(403, text="blocked by a proxy"), 503),
    (httpx.Response(302, headers={"Location": "https://other.example.test"}), 503),
])
def test_expired_denied_or_invalid_app_session(connect_app, reply, status):
    app = connect_app(lambda upstream: reply)
    assert request(
        app,
        "POST",
        URL,
        headers={"Cookie": COOKIE, "Origin": ORIGIN},
        files={"file": ("doc.md", DOC.replace("IT-FIN-008", "IT-FIN-010"))},
        data={"mode": "new"},
    ).status_code == status
    assert app.state.intake.jobs == {}


def test_disabled_employee_upload_policy_is_denied_before_form_parsing(connect_app):
    from old_workflow_policy import DEFAULT_WORKFLOW_POLICY, read_old

    raw = DEFAULT_WORKFLOW_POLICY.model_dump(mode="json")
    raw["upload"]["roles"]["EMPLOYEE"]["enabled"] = False
    app = connect_app(lambda upstream: httpx.Response(200, json={**ACCOUNT, "role": "employee"}))
    app.state.upload_review_policy = read_old(raw)
    assert request(app, "POST", URL, headers={"Cookie": COOKIE, "Origin": ORIGIN}).status_code == 403
    assert app.state.intake.jobs == {}


def test_app_timeout_fails_closed(connect_app):
    def timeout(upstream):
        raise httpx.ReadTimeout("fixture timeout")

    app = connect_app(timeout)
    assert request(app, "POST", URL, headers={"Cookie": COOKIE, "Origin": ORIGIN}).status_code == 503


@pytest.mark.parametrize("value", ["http://app.example.test", "https://user@app.example.test",
                                    "https://app.example.test/auth", "https://app.example.test:bad"])
def test_app_endpoint_requires_https_origin(value):
    with pytest.raises(ValueError, match="PIPE_AUTH_APP_ORIGIN"):
        https_origin(value, "PIPE_AUTH_APP_ORIGIN")


@pytest.mark.parametrize("reply, code", [(lambda req: httpx.Response(403), "HTTP_403"), (lambda req: httpx.Response(200, json={}), "INVALID_BODY")])
def test_the_reason_a_login_could_not_be_checked_is_logged(connect_app, caplog, reply, code):
    """`503` 만으로는 앞단이 막은 것인지 알 수 없음. 사용자와 주소는 남기지 않음."""
    client = connect_app(reply)
    assert request(client, "GET", f"{URL}/1", headers={"Cookie": COOKIE}).status_code == 503
    assert [(r.event, r.code) for r in caplog.records if getattr(r, "event", "") == "auth.unavailable"] == [("auth.unavailable", code)]
