"""Synthetic APP responses only. No capture or review creation service is started."""
import base64
import os
from unittest import TestCase
from unittest.mock import patch

from fastapi.testclient import TestClient
import httpx

from ui.api_client import SESSION_COOKIE
from ui.main import create_app

ORIGIN = "https://web01.test"
HX = {"Origin": ORIGIN, "HX-Request": "true"}
CAPTURE = "/ui/qa/capture"
IMPACT = "/ui/admin/documents?view=law_impact"
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=")


class Fixture:
    authenticated = True
    role = "admin"
    can_review = True
    deny = ""
    empty = False

    def __init__(self):
        self.calls = []
        self.answer = {
            "result": "answered", "answer": [{"text": "증빙을 첨부한 뒤 결재를 다시 요청하세요.", "citations": ["c1"]}],
            "evidence": [{"doc_id": "FIN-01", "doc_version": "v3", "chunk_id": "c1", "title": "경비 정산 규정",
                          "clause_label": "제8조", "doc_type": "official_policy", "allowed": True}],
        }
        self.task = {
            "task_id": "10000000-0000-4000-8000-000000000001", "task_type": "law_impact", "status": "pending",
            "target_id": "FIN-01", "title": "경비 정산 규정", "doc_version": "v3",
            "version_id": "20000000-0000-4000-8000-000000000002", "law_id": "TEST-01", "law_version": "제2판",
        }
        law = {"law_id": "TEST-01", "title": "가상 증빙관리법", "clause": "제5조"}
        self.detail = {
            **self.task, "policy_clause": "제8조", "policy_text": "증빙 서류를 3년간 보관한다.",
            "previous_law": {**law, "version": "제1판", "effective_from": "2025-01-01", "text": "증빙 보관 기간은 3년이다."},
            "law": {**law, "version": "제2판", "effective_from": "2027-01-01", "text": "증빙 보관 기간은 5년이다."},
        }
        self.current = {"version_id": self.task["version_id"], "doc_version": "v3"}

    def handle(self, request):
        path = request.url.path
        self.calls.append(request)
        if path == self.deny:
            return httpx.Response(403, json={"error": {"code": "ACL_DENIED", "message": "PRIVATE", "trace_id": "t"}})
        if path == "/api/v1/ui/context":
            data = {"departments": {"FIN": "재무팀"}, "account_dept": "FIN", "authenticated": self.authenticated,
                    "workflow_capabilities": {"can_review": self.can_review}}
        elif path == "/api/v1/auth/me":
            data = {"role": self.role, "name": "검증 사용자", "user_id": "synthetic"}
        elif path == "/api/v1/search/documents":
            data = {"documents": []}
        elif path == "/api/v1/ojt/questions":
            data = {"questions": []}
        elif path == "/api/v1/qa/capture":
            data = self.answer
        elif path == "/api/v1/qa/answers":
            data = {"result": "insufficient_evidence", "status": {"is_fallback": False},
                    "trace_id": "ordinary", "message": "일반 질문 응답"}
        elif path == "/admin/v1/documents":
            data = {"documents": []}
        elif path == "/admin/v1/review-tasks":
            assert request.url.params["task_type"] == "law_impact"
            data = {"tasks": [] if self.empty else [self.task]}
        elif path == "/admin/v1/review-tasks/" + self.task["task_id"]:
            data = self.detail
        elif path == "/admin/v1/documents/FIN-01":
            data = {"doc_id": "FIN-01", "doc_type": "official_policy", "current": self.current}
        else:
            raise AssertionError(path)
        return httpx.Response(200, json=data)

    def client(self, enabled=True):
        flags = {"WEB_LOCAL_LOGIN_ENABLED": "true", "WEB_EXTENDED_API_ENABLED": "true",
                 "WEB_CAPTURE_ENABLED": str(enabled).lower(),
                 "WEB_LAW_IMPACT_ENABLED": str(enabled).lower()}
        with patch.dict(os.environ, flags):
            app = create_app(public_origin=ORIGIN, api_origin="https://app.test", transport=httpx.MockTransport(self.handle))
        return TestClient(app, base_url=ORIGIN, client=("127.0.0.1", 50000))


class WebTests(TestCase):
    def setUp(self):
        self.api = Fixture()
        self.web = self.enterContext(self.api.client())
        self.web.cookies.set(SESSION_COOKIE, "synthetic")

    def send(self, data=PNG, scope="FIN-01", headers=HX):
        return self.web.post(CAPTURE, files={"image": ("private.png", data, "image/png")},
                             data={"question": "어떻게 처리하나요?", "doc_ids": scope}, headers=headers)

    def test_disabled_and_guest(self):
        with self.api.client(False) as web:
            self.assertNotIn("capture-tools", web.get("/ui").text)
            self.assertEqual(web.post(CAPTURE).status_code, 404)
            self.assertEqual(web.get(IMPACT).status_code, 404)
        self.api.authenticated = False
        self.assertNotIn("capture-tools", self.web.get("/ui").text)
        self.assertEqual(self.send().headers["HX-Redirect"], "/login")
        self.assertNotIn("/api/v1/qa/capture", [r.url.path for r in self.api.calls])

    def test_capture_scope_and_no_pipe_or_filename(self):
        self.assertIn("처리 후 폐기", self.web.get("/ui").text)
        result = self.send()
        self.assertEqual(result.status_code, 200)
        self.assertIn("no-store", result.headers["cache-control"])
        self.assertIn("경비 정산 규정", result.text)
        self.assertIn("FIN-01?doc_version=v3&amp;chunk_id=c1", result.text)
        [sent] = [r for r in self.api.calls if r.method == "POST"]
        self.assertEqual(sent.url.path, "/api/v1/qa/capture")
        self.assertIn(PNG, sent.content)
        self.assertIn(b"FIN-01", sent.content)
        self.assertNotIn(b"private.png", sent.content)
        self.assertIn(SESSION_COOKIE, sent.headers["cookie"])

    def test_invalid_input_never_forwarded(self):
        self.assertEqual(self.send(headers={"Origin": "https://other.test"}).status_code, 403)
        for data in (b"text", PNG + bytes(960 * 1024), PNG + bytes(1024 * 1024)):
            self.assertEqual(self.send(data).status_code, 422)
        self.assertEqual(self.send(scope="../").status_code, 422)
        self.assertFalse(any(r.method == "POST" for r in self.api.calls))

    def test_recognition_and_evidence_are_distinct(self):
        for kind, expected in [("recognition_failed", "인식하지 못했습니다"), ("insufficient_evidence", "근거를 찾지 못했습니다")]:
            self.api.answer = {"result": kind, "message": "PRIVATE"}
            response = self.send()
            self.assertIn(expected, response.text)
            self.assertNotIn("PRIVATE", response.text)

    def test_untrusted_sources_and_broken_citations_hide_entire_answer(self):
        source = self.api.answer["evidence"][0]
        for override in ({"allowed": False}, {"allowed": None}, {"allowed": 1}, {"doc_id": "HR-02"},
                         {"chunk_id": "missing"}, {"doc_type": "benchmark_reference"}):
            self.api.answer["evidence"] = [{**source, **override}]
            result = self.send()
            self.assertEqual(result.status_code, 502)
            self.assertNotIn("정산 규정", result.text)
            self.assertNotIn("증빙을 첨부", result.text)
        self.api.deny = "/api/v1/qa/capture"
        result = self.send()
        self.assertEqual(result.status_code, 403)
        self.assertNotIn("PRIVATE", result.text)

    def test_impact_status_and_comparison(self):
        self.assertIn("법령 영향", self.web.get("/ui/admin/documents").text)
        for key, label in [("pending", "검수 대기"), ("approved", "승인"), ("rejected", "반려"), ("revoked", "철회")]:
            self.api.detail["status"] = self.api.task["status"] = key
            response = self.web.get(IMPACT + "&selected=" + self.api.task["task_id"])
            self.assertEqual(response.status_code, 200)
            for text in ("경비 정산 규정", "v3", "제1판", "제2판", "2025-01-01", "2027-01-01", "가상 증빙관리법", label):
                self.assertIn(text, response.text.split('id="impact-detail"')[1])
            self.assertNotIn("/approve", response.text)
        self.assertTrue(all(r.method == "GET" for r in self.api.calls))

    def test_empty_or_stale_selection_never_fetches_another_task(self):
        self.api.empty = True
        self.assertIn("검수 건이 없습니다", self.web.get(IMPACT).text)
        self.api.empty = False
        self.assertEqual(self.web.get(IMPACT + "&selected=unknown").status_code, 409)
        self.assertFalse(any("/review-tasks/" in r.url.path for r in self.api.calls))

    def test_impact_forbidden(self):
        self.api.can_review = False
        self.assertEqual(self.web.get(IMPACT).status_code, 403)
        self.api.can_review = True
        self.api.role = "employee"
        self.assertEqual(self.web.get(IMPACT).status_code, 403)
        self.assertFalse(any("/admin/" in r.url.path for r in self.api.calls))
        self.api.role = "admin"
        self.api.deny = "/admin/v1/documents/FIN-01"
        response = self.web.get(IMPACT)
        self.assertEqual(response.status_code, 403)
        self.assertNotIn("PRIVATE", response.text)
        self.assertNotIn("경비 정산 규정", response.text)

    def test_mismatch_hides_comparison(self):
        for obj, change in [(self.api.detail, {"status": "approved"}), (self.api.detail, {"doc_version": "v2"}),
                            (self.api.detail["law"], {"version": "제3판"}), (self.api.current, {"doc_version": "v4"}),
                            (self.api.current, {"version_id": self.api.task["task_id"]})]:
            with patch.dict(obj, change):
                response = self.web.get(IMPACT)
                self.assertEqual(response.status_code, 409)
                self.assertIn("판본이 변경", response.text)
                self.assertNotIn("가상 증빙관리법", response.text)
        self.api.task["task_type"] = "doc_classify"
        self.assertEqual(self.web.get(IMPACT).status_code, 502)
