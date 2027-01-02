"""Run the WEB and APP entry points over independent loopback listeners."""
from contextlib import contextmanager
import os
import socket
from threading import Thread
import time
from unittest import TestCase
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
import httpx
import uvicorn

from rag_api.contracts.common import ApiError
from rag_api.auth.login import COOKIE
from rag_api.contracts.documents import DocumentResponse
from rag_api.contracts.search import SearchResponse
from rag_api.main import create_app as create_api
from ui.main import create_app as create_web


@contextmanager
def listen(app_factory, *, lifespan):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app_factory(origin), lifespan=lifespan, access_log=False, log_level="error"))
        thread = Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 5
            while not server.started and thread.is_alive() and time.monotonic() < deadline:
                time.sleep(0.01)
            if not server.started:
                raise RuntimeError("Loopback test server did not start")
            yield origin
        finally:
            server.should_exit = True
            thread.join(timeout=5)
            if thread.is_alive():
                raise RuntimeError("Loopback test server did not stop")


def caller(args):
    """앱이 넘긴 사용자 정보. 인자의 자리와 감싼 모양은 앱이 바꿀 수 있어 찾아서 봄."""
    found = (getattr(arg, "ctx", arg) for arg in args)
    return next(ctx for ctx in found if hasattr(ctx, "principal_type"))


class AppContractTests(TestCase):
    def test_expired_session_keeps_public_acl_and_requires_auth_for_qa(self):
        origin = "https://upmutok.test"
        settings = {"AUTH_MODE": "local", "AUTH_PUBLIC_ORIGIN": origin,
                    "AUTH_HMAC_KEY": "fixture-hmac-key-for-tests-only-12345",
                    "AUTH_DATABASE_URL": "postgresql://rag_auth@localhost/fixture",
                    "FORWARDED_ALLOW_IPS": "127.0.0.1"}
        with patch.dict(os.environ, settings):
            api = create_api()
        api.state.active_pack = "fixture"
        api.state.departments = {}
        api.state.engine = api.state.rules = api.state.pool = None
        api.state.login_service = AsyncMock()
        api.state.login_service.session.return_value = None
        result = SearchResponse(
            active_pack="fixture", documents=[], reference_templates=[], reference_cases=[],
            term_cards=[], concepts=[], related_laws=[], notices=[], next_cursor=None, total=0,
            status={"is_fallback": False}, trace_id="srch-fixture",
        )
        search = AsyncMock(return_value=result)

        async def view(*args, ip):
            self.assertEqual(caller(args).principal_type, "anonymous")
            doc_id, trace = next(arg for arg in args if arg in ("PUBLIC", "PRIVATE")), args[-1]
            if doc_id == "PRIVATE":
                raise ApiError(404, "NOT_FOUND", "문서를 찾을 수 없습니다.")
            return DocumentResponse(doc_id=doc_id, title="공개 문서", doc_type="official_policy",
                                    source_tier=1, dept_owner="HR", dept_name="인사팀",
                                    version_id="1d78f4dc-51c0-4449-a786-bde813339735",
                                    doc_version="v1", effective_from="2026-11-24", effective_to=None,
                                    is_current=True, version_badge=None, body="공개", versions=[],
                                    workflow=None, trace_id=trace, location=None)

        client = TestClient(api, base_url=origin, headers={"Cookie": f"{COOKIE}=expired"})
        self.addCleanup(client.close)
        with patch("rag_api.search.service.search_documents", search), patch("rag_api.documents.service.view", view):
            self.assertFalse(client.get("/api/v1/ui/context").json()["authenticated"])
            self.assertEqual(client.post("/api/v1/search/documents", json={"query": "출장"}).status_code, 200)
            self.assertEqual(caller(search.await_args.args).principal_type, "anonymous")
            self.assertEqual(client.get("/api/v1/documents/PUBLIC").status_code, 200)
            self.assertEqual(client.get("/api/v1/documents/PRIVATE").status_code, 404)
            self.assertEqual(client.post("/api/v1/qa/answers", json={"question": "출장"}).status_code, 401)
            self.assertEqual(client.get("/api/v1/auth/me").status_code, 401)
            self.assertEqual(client.post("/api/v1/auth/logout", headers={"Origin": "https://other.test"}).status_code, 403)
            api.state.login_service.logout.assert_not_awaited()

    def test_forwarded_proxy_allowlist_rejects_nonliteral_peers(self):
        for peer in ("*", "172.18.0.0/16", "proxy.internal", "0.0.0.0"):
            with self.subTest(peer=peer), patch.dict(os.environ, {"FORWARDED_ALLOW_IPS": peer}):
                with self.assertRaisesRegex(RuntimeError, "explicit proxy IP"):
                    create_api()

    def test_public_search_document_policy_and_qa_approval(self):
        api = create_api()
        api.state.active_pack = "fixture"
        api.state.departments = {"HR": "인사팀"}
        api.state.engine = api.state.rules = api.state.pool = None
        result = SearchResponse(
            active_pack="fixture", documents=[], reference_templates=[], reference_cases=[],
            term_cards=[], concepts=[], related_laws=[], notices=[], next_cursor=None, total=0,
            status={"is_fallback": True}, trace_id="srch-fixture",
        )
        search = AsyncMock(return_value=result)
        view = AsyncMock(side_effect=ApiError(403, "ACL_DENIED", "열람 권한이 없는 문서입니다.",
                                              {"dept_name": "인사팀", "text": "협조전 제출"}))
        peer_ports = set()

        @api.middleware("http")
        async def collect_peer_ports(request, call_next):
            peer_ports.add(request.client.port)
            return await call_next(request)

        with patch("rag_api.search.service.search_documents", search), patch("rag_api.documents.service.view", view):
            with listen(lambda _: api, lifespan="off") as api_origin:
                make_web = lambda origin: create_web(api_origin=api_origin, public_origin=origin)
                with listen(make_web, lifespan="on") as web_origin, httpx.Client(base_url=web_origin, trust_env=False) as client:
                    headers = {"Origin": web_origin, "HX-Request": "true", "X-Role": "ADMIN"}
                    home = client.get("/ui")
                    self.assertEqual(home.status_code, 200)
                    self.assertIn("인사팀", home.text)
                    rendered = client.post("/ui/search", data={"query": "출장"}, headers=headers)
                    self.assertEqual(rendered.status_code, 200)
                    self.assertIn("일부 검색 기능에 제한", rendered.text)
                    self.assertEqual(caller(search.await_args.args).principal_type, "anonymous")
                    missing = client.post("/ui/search", data={"query": ""}, headers=headers)
                    self.assertEqual(missing.status_code, 422)
                    doc = client.get("/ui/documents/PRIVATE?doc_version=v1&chunk_id=c1", headers=headers)
                    self.assertEqual(doc.status_code, 403)
                    self.assertIn("협조전 제출", doc.text)
                    qa = client.post("/ui/qa", data={"question": "출장"}, headers=headers)
                    self.assertEqual(qa.status_code, 401)
                    self.assertIn("로그인이 필요", qa.text)
                self.assertEqual(len(peer_ports), 1, "WEB should reuse its APP connection")

        api_client = TestClient(api)
        self.addCleanup(api_client.close)
        self.assertEqual(api_client.get("/ui").status_code, 404)
        self.assertEqual(api_client.post("/api/v1/qa/answers", json={"question": "출장"},
                                         headers={"X-Role": "ADMIN"}).status_code, 401)
