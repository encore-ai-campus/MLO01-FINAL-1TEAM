"""Run WEB through APP's real router, request validation and error handlers."""
from unittest import TestCase
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
import httpx

from rag_api.contracts.common import ApiError
from rag_api.contracts.search import SearchResponse
from rag_api.main import create_app as create_api
from ui.main import create_app as create_web


class AppContractTests(TestCase):
    def test_public_search_document_policy_and_qa_approval(self):
        api = create_api()
        api.state.active_pack = "fixture"
        api.state.departments = {"HR": "인사팀"}
        api.state.engine = api.state.rules = api.state.pool = None
        result = SearchResponse(
            active_pack="fixture", documents=[], reference_templates=[], reference_cases=[],
            term_cards=[], concepts=[], notices=[], next_cursor=None, total=0,
            status={"is_fallback": True}, trace_id="srch-fixture",
        )
        search = AsyncMock(return_value=result)
        view = AsyncMock(side_effect=ApiError(403, "ACL_DENIED", "열람 권한이 없는 문서입니다.",
                                              {"dept_name": "인사팀", "text": "협조전 제출"}))
        connection = httpx.ASGITransport(app=api)
        web = create_web(api_origin="http://api", public_origin="https://testserver", transport=connection)
        with patch("rag_api.search.service.search_documents", search), patch("rag_api.documents.service.view", view):
            with TestClient(web, base_url="https://testserver") as client:
                headers = {"Origin": "https://testserver", "HX-Request": "true", "X-Role": "ADMIN"}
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

        api_client = TestClient(api)
        self.addCleanup(api_client.close)
        self.assertEqual(api_client.get("/ui").status_code, 404)
        self.assertEqual(api_client.post("/api/v1/qa/answers", json={"question": "출장"},
                                         headers={"X-Role": "ADMIN"}).status_code, 401)
