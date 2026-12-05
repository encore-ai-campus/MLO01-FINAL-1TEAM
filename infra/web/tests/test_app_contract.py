"""Run the WEB and APP entry points over independent loopback listeners."""
from contextlib import contextmanager
import socket
from threading import Thread
import time
from unittest import TestCase
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
import httpx
import uvicorn

from rag_api.contracts.common import ApiError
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


class AppContractTests(TestCase):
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
                    self.assertEqual(search.await_args.args[4].principal_type, "anonymous")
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
