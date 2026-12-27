"""업무 팩 목록의 인증, 기동 설정, PostgreSQL 조회를 HTTP로 확인."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import asyncpg
import pytest
from fakes import tiny_tokenizer_path, tiny_tokenizer_sha256
from test_api_rate_limits import NOW, http, isolated_db, user

from rag_api.main import create_app
from rag_shared import account_state
from rag_shared.auth_context import AuthContext, get_auth_context
from rag_shared.errors import ApiError

URL = "/admin/v1/packs"


def assert_error(response, status, code):
    assert response.status_code == status, response.text
    assert response.headers["Cache-Control"] == "no-store"
    assert response.headers.get("WWW-Authenticate") == ("Bearer" if status == 401 else None)
    error = response.json()["error"]
    assert error["code"] == code and error["trace_id"].startswith("adm-")
    return error


@pytest.mark.parametrize("actor, status, code", [
    ("anonymous", 401, "UNAUTHENTICATED"),
    ("system", 401, "UNAUTHENTICATED"),
    ("pending", 403, "ACCOUNT_PENDING"),
    ("revision", 403, "ACCOUNT_PENDING"),
    ("rejected", 403, "ACCOUNT_REJECTED"),
    ("inactive", 403, "ACCOUNT_INACTIVE"),
    ("employee", 403, "ROLE_REQUIRED"),
    ("new_hire", 403, "ROLE_REQUIRED"),
    ("dept_manager", 403, "ROLE_REQUIRED"),
    ("missing_uuid", 503, "SERVICE_UNAVAILABLE"),
    ("missing_status", 503, "SERVICE_UNAVAILABLE"),
])
def test_pack_list_auth_stops_before_select(monkeypatch, actor, status, code):
    monkeypatch.setattr(account_state, "read_account", AsyncMock(return_value={"approved": True, "expired": False, "granted_depts": []}))
    contexts = {
        "system": AuthContext(principal_type="system", active_pack="it_service", snapshot_at=NOW),
        "pending": user(role=None, status="PENDING"),
        "revision": user(role=None, status="REVISION_REQ"),
        "rejected": user(role=None, status="REJECTED"),
        "employee": user(role="EMPLOYEE"),
        "new_hire": user(role="NEW_HIRE"),
        "dept_manager": user(role="DEPT_MANAGER"),
        "missing_uuid": user(uid=None, role="ADMIN"),
        "missing_status": user(role="ADMIN", status=None),
    }

    async def resolver(request=None):
        if actor == "inactive":
            raise ApiError(403, "ACCOUNT_INACTIVE", "인증 모듈의 중지 응답")
        return contexts[actor]

    malformed = actor in {"missing_uuid", "missing_status"}
    app = create_app(auth_resolver=None if actor == "anonymous" or malformed else resolver)
    if malformed:
        # 직접 연결한 합성 컨텍스트도 공용 라우터 관문에서 차단한다.
        app.dependency_overrides[get_auth_context] = resolver
    app.state.active_pack = "it_service"
    app.state.pool = SimpleNamespace(fetch=AsyncMock())

    async def run():
        async with http(app) as client:
            error = assert_error(await client.get(URL), status, code)
            if actor == "inactive":
                assert error["message"] == "인증 모듈의 중지 응답"
        app.state.pool.fetch.assert_not_awaited()

    asyncio.run(run())


def test_pack_list_uses_db_setting_and_queries_v23_documents(monkeypatch):
    monkeypatch.setenv("ACTIVE_PACKS", "base,ignored_env_pack")
    monkeypatch.setenv("VECTOR_CHANNEL_ENABLED", "false")
    monkeypatch.setenv("EMBED_BASE_URL", "http://127.0.0.1:1/v1")
    monkeypatch.setenv("EMBED_TOKENIZER_PATH", tiny_tokenizer_path())
    monkeypatch.setenv("EMBED_TOKENIZER_SHA256", tiny_tokenizer_sha256())
    monkeypatch.setenv("LLM_BASE_URL", "")

    async def resolver(request):
        return user(role="ADMIN").model_copy(update={"active_pack": "ecommerce"})

    async def run():
        async with isolated_db() as db:
            owner = db.owner
            await owner.execute("""
                GRANT SELECT ON department, ontology_concept, chunk, document_version TO rag_app;
                GRANT SELECT (current_version_id, knowledge_pack) ON document TO rag_app;
                UPDATE system_setting
                SET setting_value = '{"active_pack": "ecommerce", "active_packs": ["base", "ecommerce"]}'::jsonb
                WHERE setting_key = 'active_packs';
            """)
            monkeypatch.setenv("DATABASE_URL", db.dsn("rag_app"))
            app = create_app(auth_resolver=resolver)
            async with app.router.lifespan_context(app), http(app) as client:
                assert tuple(await app.state.pool.fetchrow("SELECT session_user, current_user")) == ("rag_app", "rag_app")
                monkeypatch.setenv("ACTIVE_PACKS", "base,it_service")

                async def add_documents(*docs):
                    await owner.executemany("""
                        INSERT INTO document (doc_id, title, doc_type, knowledge_pack, dept_owner)
                        VALUES ($1, '합성 업무 팩 문서', 'official_policy', $2, 'FIN')
                    """, docs)

                async def expect_list(packs):
                    response = await client.get(URL)
                    assert response.status_code == 200, response.text
                    assert response.headers["Cache-Control"] == "private, no-store"
                    body = response.json()
                    assert body.pop("trace_id").startswith("adm-")
                    assert body == {
                        "active_pack": "ecommerce",
                        "available_packs": packs,
                        "status": "partial_sync",
                        "sync_details": {"app": "synced", "pipe": "unreachable"},
                    }

                await add_documents(("PACK-BASE", "base"), ("PACK-BENCH", "benchmark"))
                await expect_list([])
                await add_documents(("PACK-IT-1", "it_service"), ("PACK-IT-2", "it_service"))
                await expect_list(["it_service"])
                await add_documents(("PACK-ECO", "ecommerce"))
                await expect_list(["ecommerce", "it_service"])

                await owner.execute("REVOKE SELECT ON document FROM rag_app")
                assert_error(await client.get(URL), 500, "INTERNAL_ERROR")
                with monkeypatch.context() as patch:
                    class BrokenAcquire:
                        async def __aenter__(self):
                            raise asyncpg.PostgresConnectionError("synthetic connection loss")

                        async def __aexit__(self, *args):
                            return False

                    called = []

                    def broken_acquire():
                        called.append(1)
                        return BrokenAcquire()

                    patch.setattr(app.state, "pool", SimpleNamespace(acquire=broken_acquire))
                    assert_error(await client.get(URL), 503, "SERVICE_UNAVAILABLE")
                    assert len(called) == 1

    asyncio.run(run())
