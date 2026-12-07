import json
import os
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
import httpx

from ui.api_client import MAX_RESPONSE_BYTES, SESSION_COOKIE
from ui.main import create_app

ORIGIN = "https://testserver"
HX = {"Origin": ORIGIN, "HX-Request": "true"}
CONTEXT = {"departments": {"HR": "인사팀"}, "account_dept": None}


def error(request, status, code, message, **extra):
    return httpx.Response(status, json={"error": {"code": code, "message": message, "trace_id": "app-test", **extra}})


class UiTests(unittest.TestCase):
    def open_ui(self, handle, *, demo=False):
        app = create_app(api_origin="https://app.test", public_origin=ORIGIN, demo_enabled=demo,
                         transport=httpx.MockTransport(handle))
        return TestClient(app, base_url=ORIGIN)

    def test_pages_assets_demo_and_readiness(self):
        with self.open_ui(lambda r: httpx.Response(200, json=CONTEXT), demo=True) as client:
            home = client.get("/ui")
            self.assertIn('hx-post="https://testserver/ui/search"', home.text)
            self.assertIn("업무톡 도움말", home.text)
            self.assertIn("공개 도움말 검색어", home.text)
            self.assertIn("주제별 도움말", home.text)
            self.assertNotIn('id="desk-ask-panel"', home.text)
            self.assertNotIn('id="work-chat"', home.text)
            demo = client.get("/ui/demo").text
            self.assertIn('id="login-form" data-auth-view="login" method="post"', demo)
            self.assertIn('id="application-verification" method="post"', demo)
            self.assertNotIn('name="password" type="password" value=', demo)
            for path in ("js/htmx.min.js", "css/upmutok.css", "images/question-desk-favicon.png"):
                self.assertEqual(client.get(f"/ui/static/{path}").status_code, 200)
            self.assertEqual(client.get("/readyz").status_code, 200)
        with self.open_ui(lambda r: httpx.Response(200, json=CONTEXT)) as client:
            self.assertEqual(client.get("/ui/demo").status_code, 404)
            self.assertNotIn("화면 시연", client.get("/ui").text)

    def test_erp_landing_routes_by_role_and_protects_onboarding(self):
        roles = {"new": "NEW_HIRE", "employee": "EMPLOYEE", "admin": "ADMIN", "lead": "DEPT_MANAGER"}

        def handle(request):
            role = roles.get(request.headers.get("Cookie", "").partition("=")[2])
            return httpx.Response(200, json={
                **CONTEXT, "authenticated": bool(role), "role": role, "account_dept": "HR" if role else None,
                "ojt_questions": ["첫날 준비물은 무엇인가요?"] if role == "NEW_HIRE" else [],
            })

        with self.open_ui(handle) as client:
            for session, destination in (("new", "/ui/onboarding"), ("employee", "/ui"),
                                         ("admin", "/ui/console"), ("lead", "/ui/console")):
                with self.subTest(session=session):
                    headers = {"Cookie": f"{SESSION_COOKIE}={session}"}
                    landing = client.get("/ui/start", headers=headers, follow_redirects=False)
                    self.assertEqual(landing.headers["Location"], destination)
            new_hire = client.get("/ui/onboarding", headers={"Cookie": f"{SESSION_COOKIE}=new"})
            self.assertIn("첫날 준비물은 무엇인가요?", new_hire.text)
            self.assertIn('hx-post="https://testserver/ui/qa"', new_hire.text)
            employee = {"Cookie": f"{SESSION_COOKIE}=employee"}
            self.assertEqual(client.get("/ui/onboarding", headers=employee).status_code, 403)
            main = client.get("/ui", headers=employee)
            self.assertIn('class="erp-sidebar"', main.text)
            self.assertIn('class="erp-nav-menu"', main.text)
            self.assertIn('id="work-chat-panel"', main.text)
            self.assertIn('<div id="desk-ask-panel" hidden>', main.text)
            self.assertNotIn("주제별 도움말", main.text)

    def test_local_login_page_is_rendered_only_by_enabled_web(self):
        handle = lambda request: httpx.Response(200, json=CONTEXT)
        with self.open_ui(handle) as client:
            self.assertEqual(client.get("/login").status_code, 404)
        with patch.dict(os.environ, {"WEB_LOCAL_LOGIN_ENABLED": "true"}):
            with self.open_ui(handle) as client:
                self.assertIn('href="https://testserver/login"', client.get("/ui").text)
                login = client.get("/login")
                self.assertEqual(login.status_code, 200)
                self.assertIn('id="credentials" method="post"', login.text)
                self.assertNotIn('id="work-chat"', login.text)
                self.assertEqual(client.get("/ui/static/login/login.js").status_code, 200)

    def test_chat_reuses_qa_api_without_changing_normal_answer(self):
        def handle(request):
            self.assertEqual(request.url.path, "/api/v1/qa/answers")
            self.assertEqual(json.loads(request.content), {"question": "출장비"})
            if request.headers.get("Cookie") != f"{SESSION_COOKIE}=session-one":
                return error(request, 401, "UNAUTHENTICATED", "로그인이 필요합니다.")
            return httpx.Response(200, json={
                "result": "fallback_excerpts", "status": {"is_fallback": True}, "trace_id": "qa-chat",
                "excerpts": [{"title": "출장비 규정", "text": "<근거>",
                              "doc_id": "TRAVEL", "doc_version": "v1", "chunk_id": "c1"}],
                "notices": [],
            })

        with self.open_ui(handle) as client:
            data = {"question": "출장비", "surface": "chat"}
            self.assertEqual(client.post("/ui/qa", headers=HX, data=data).status_code, 401)
            headers = {**HX, "Cookie": f"{SESSION_COOKIE}=session-one"}
            reply = client.post("/ui/qa", headers=headers, data=data)
            self.assertEqual(reply.status_code, 200)
            self.assertIn('class="work-chat-message"', reply.text)
            self.assertIn("확인 가능한 원문 발췌", reply.text)
            self.assertIn("&lt;근거&gt;", reply.text)
            self.assertIn("chunk_id=c1", reply.text)
            normal = client.post("/ui/qa", headers=headers, data={"question": "출장비"})
            self.assertIn('aria-label="AI 답변"', normal.text)
            self.assertNotIn('class="work-chat-message"', normal.text)

    def test_public_search_fallback_external_cases_and_filters(self):
        def handle(request):
            if request.url.path.endswith("/context"):
                return httpx.Response(200, json=CONTEXT)
            self.assertEqual(request.url.path, "/api/v1/search/documents")
            self.assertEqual(json.loads(request.content), {
                "query": "출장", "dept_filter": ["HR"], "include_benchmark": True, "cursor": None,
            })
            return httpx.Response(200, json={
                "total": 1, "status": {"is_fallback": True}, "documents": [], "reference_templates": [],
                "reference_cases": [{"doc_id": "FORM", "doc_version": "v1", "doc_type": "benchmark_reference",
                                     "title": "<사례>", "dept_name": "인사팀", "snippets": []}],
                "term_cards": [], "notices": [{"kind": "discoverable", "title": "<문서>", "dept_name": "인사팀",
                                               "text": "협조전 제출"}], "next_cursor": "next",
            })

        with self.open_ui(handle) as client:
            data = {"query": "출장", "dept_filter": "HR", "include_benchmark": "true"}
            fragment = client.post("/ui/search", data=data, headers=HX)
            self.assertEqual(fragment.headers["X-Upmutok-Fragment"], "true")
            self.assertIn("일부 검색 기능에 제한", fragment.text)
            self.assertIn('value="next"', fragment.text)
            self.assertIn('name="dept_filter" value="HR"', fragment.text)
            self.assertIn("협조전 제출", fragment.text)
            self.assertIn("&lt;문서&gt;", fragment.text)
            self.assertIn("&lt;사례&gt;", fragment.text)
            self.assertIn("doc_version=v1", fragment.text)
            full = client.post("/ui/search", data=data, headers={"Origin": ORIGIN})
            self.assertIn('id="ui-result"', full.text)
            self.assertIn("협조전 제출", full.text)

    def test_console_uses_app_session_role_and_hides_unconfigured_upload(self):
        roles = {"manager": "dept_manager", "admin": "admin", "employee": "employee"}

        def handle(request):
            session = request.headers.get("Cookie", "").partition("=")[2]
            role = roles.get(session)
            if request.url.path == "/api/v1/auth/me":
                if not role:
                    return error(request, 401, "UNAUTHENTICATED", "로그인이 필요합니다.")
                return httpx.Response(200, json={"role": role})
            self.assertEqual(request.url.path, "/api/v1/ui/context")
            return httpx.Response(200, json={
                **CONTEXT, "authenticated": bool(role), "role": role.upper() if role else None,
            })

        with self.open_ui(handle) as client:
            self.assertEqual(client.get("/ui/console").status_code, 404)
        with patch.dict(os.environ, {"WEB_LOCAL_LOGIN_ENABLED": "true", "WEB_INGESTION_ENABLED": "false"}):
            with self.open_ui(handle) as client:
                employee = {"Cookie": f"{SESSION_COOKIE}=employee", "X-Role": "ADMIN"}
                self.assertEqual(client.get("/ui/console", headers=employee).status_code, 403)
                self.assertNotIn("/ui/console", client.get("/ui", headers=employee).text)
                anonymous = client.get("/ui/console", follow_redirects=False)
                self.assertEqual((anonymous.status_code, anonymous.headers["Location"]), (303, "/login"))
                manager = {"Cookie": f"{SESSION_COOKIE}=manager"}
                page = client.get("/ui/console", headers=manager)
                self.assertIn('id="team-registration"', page.text)
                self.assertNotIn('id="pending-accounts"', page.text)
                self.assertNotIn('id="ingestion-upload"', page.text)
                self.assertIn("/ui/console", client.get("/ui", headers=manager).text)
        with patch.dict(os.environ, {"WEB_LOCAL_LOGIN_ENABLED": "true", "WEB_INGESTION_ENABLED": "true"}):
            with self.open_ui(handle) as client:
                page = client.get("/ui/console", headers={"Cookie": f"{SESSION_COOKIE}=admin"})
                self.assertIn('id="pending-accounts"', page.text)
                self.assertNotIn('id="team-registration"', page.text)
                self.assertIn('id="ingestion-upload"', page.text)
                self.assertEqual(page.headers["Cache-Control"], "private, no-store")

    def test_embedding_and_inference_fallback_keep_the_available_content(self):
        def handle(request):
            if request.url.path == "/api/v1/search/documents":
                return httpx.Response(200, json={
                    "total": 0, "status": {"is_fallback": True, "reason_codes": ["EMBEDDING_UNAVAILABLE"]},
                    "documents": [], "reference_templates": [], "reference_cases": [], "term_cards": [], "notices": [],
                })
            return httpx.Response(200, json={
                "result": "fallback_excerpts", "status": {"is_fallback": True}, "trace_id": "qa-fixture",
                "excerpts": [{"title": "출장비 규정", "text": "영수증을 제출합니다.",
                              "doc_id": "TRAVEL", "doc_version": "v1", "chunk_id": "c1"}],
                "notices": [],
            })

        with self.open_ui(handle) as client:
            search = client.post("/ui/search", data={"query": "출장비"}, headers=HX)
            self.assertIn("키워드 검색 결과", search.text)
            qa = client.post("/ui/qa", data={"question": "출장비"}, headers=HX)
            self.assertIn("확인 가능한 원문 발췌", qa.text)
            self.assertIn("영수증을 제출합니다.", qa.text)
            self.assertIn("chunk_id=c1", qa.text)

    def test_qa_auth_and_no_cross_request_cookie_state(self):
        def handle(request):
            seen.append(request)
            if request.headers.get("Cookie") == f"{SESSION_COOKIE}=session-one":
                return httpx.Response(200, headers={"Set-Cookie": f"{SESSION_COOKIE}=server-cookie; Path=/"},
                                      json={"result": "answered", "trace_id": "qa-test", "status": {},
                                            "header": "외부 자료를 기준으로 안내합니다.",
                                            "answer": [{"text": "양식을 참고하세요.", "citations": ["c1"]}],
                                            "evidence": [{"doc_id": "FORM", "doc_version": "v1", "chunk_id": "c1",
                                                          "source_tier": 2, "doc_type": "standard_template", "title": "양식",
                                                          "clause_label": "표준 양식", "text": "양식 본문"}],
                                            "conflict_clauses": [], "notices": []})
            return error(request, 401, "UNAUTHENTICATED", "로그인이 필요합니다.")

        seen = []
        with self.open_ui(handle) as client:
            data = {"question": "양식"}
            signed_in = client.post("/ui/qa", data=data, headers={
                **HX, "Cookie": f"{SESSION_COOKIE}=session-one; unrelated=secret",
                "X-Role": "ADMIN", "X-User-ID": "test-user", "X-Department": "HR",
            })
            self.assertEqual(signed_in.status_code, 200)
            self.assertIn('href="#evidence-1"', signed_in.text)
            self.assertIn("chunk_id=c1", signed_in.text)
            self.assertIn("공공 표준 양식", signed_in.text)
            self.assertNotIn("set-cookie", signed_in.headers)
            self.assertEqual(seen[0].headers["X-Request-ID"], signed_in.headers["X-Request-ID"])
            for name in ("X-Role", "X-Department", "X-User-ID"):
                self.assertNotIn(name, seen[0].headers)
            self.assertEqual(seen[0].headers["Cookie"], f"{SESSION_COOKIE}=session-one")
            anonymous = client.post("/ui/qa", data=data, headers=HX)
            self.assertEqual(anonymous.status_code, 401)
            self.assertIn("로그인이 필요", anonymous.text)
            self.assertNotIn("Cookie", seen[1].headers)
            tampered = client.post("/ui/qa", data=data, headers={**HX, "Cookie": f"{SESSION_COOKIE}=tampered"})
            self.assertEqual(tampered.status_code, 401)

    def test_document_citation_and_access_denial(self):
        def handle(request):
            self.assertEqual(request.url.params["doc_version"], "v1")
            self.assertEqual(request.url.params["chunk_id"], "c1")
            if request.url.path.endswith("/RESTRICTED"):
                return error(request, 403, "ACL_DENIED", "열람 권한이 없는 문서입니다.",
                             dept_name="인사팀", text="협조전을 제출해 주세요.")
            return httpx.Response(200, json={
                "title": "출장비 규정", "doc_id": "TRAVEL", "doc_version": "v1",
                "doc_type": "official_policy", "dept_name": "인사팀", "effective_from": "2026-11-24",
                "body": "제3조 <증빙> 제출", "versions": [], "location": {"found": True, "text": "<증빙>"},
            })

        with self.open_ui(handle) as client:
            response = client.get("/ui/documents/TRAVEL?doc_version=v1&chunk_id=c1", headers=HX)
            self.assertIn('<mark id="ui-citation" tabindex="-1">&lt;증빙&gt;</mark>', response.text)
            self.assertEqual(response.headers["Cache-Control"], "private, no-store")
            denied = client.get("/ui/documents/RESTRICTED?doc_version=v1&chunk_id=c1", headers=HX)
            self.assertEqual(denied.status_code, 403)
            self.assertIn("협조전을 제출해 주세요.", denied.text)

    def test_cross_site_and_missing_origin_stop_before_api(self):
        def unreachable(request):
            self.fail("origin check must reject before reaching APP")

        with self.open_ui(unreachable) as client:
            for headers in ({}, {"Origin": "https://other.test"}, {"Origin": "null"}):
                self.assertEqual(client.post("/ui/qa", data={"question": "출장"}, headers=headers).status_code, 403)

    def test_upstream_disconnect_timeout_invalid_response_and_large_body(self):
        def timeout(request):
            raise httpx.ReadTimeout("fixture timeout")

        def disconnected(request):
            raise httpx.ConnectError("fixture unavailable")

        cases = (
            (timeout, 504),
            (disconnected, 503),
            (lambda r: error(r, 503, "SERVICE_UNAVAILABLE", "internal-only details"), 503),
            (lambda r: httpx.Response(200, html="<html>"), 502),
            (lambda r: httpx.Response(200, json={"unexpected": []}), 502),
            (lambda r: httpx.Response(200, json={"text": "x" * MAX_RESPONSE_BYTES}), 502),
            (lambda r: httpx.Response(302, headers={"Location": "http://other.test"}), 502),
        )
        for handle, status in cases:
            with self.subTest(status=status), self.open_ui(handle) as client:
                fragment = client.post("/ui/qa", data={"question": "출장"}, headers=HX)
                self.assertEqual(fragment.status_code, status)
                self.assertNotIn("internal-only details", fragment.text)
                self.assertIn("문의 번호", fragment.text)
                self.assertEqual(client.get("/healthz").status_code, 200)


if __name__ == "__main__":
    unittest.main()
