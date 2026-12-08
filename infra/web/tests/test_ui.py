import json
import os
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
import httpx
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from ui.api_client import MAX_RESPONSE_BYTES, SESSION_COOKIE
from ui.main import create_app

ORIGIN = "https://testserver"
HX = {"Origin": ORIGIN, "HX-Request": "true"}
CONTEXT = {"departments": {"HR": "인사팀"}, "account_dept": None}
WRITABLE_ACCOUNTS = {"account_management_available": True, "account_writes_enabled": True}


def error(request, status, code, message, **extra):
    return httpx.Response(status, json={"error": {"code": code, "message": message, "trace_id": "app-test", **extra}})


class UiTests(unittest.TestCase):
    def open_ui(self, handle, *, demo=False, client_ip="198.51.100.44"):
        app = create_app(api_origin="https://app.test", public_origin=ORIGIN, demo_enabled=demo,
                         transport=httpx.MockTransport(handle))
        app = ProxyHeadersMiddleware(app, trusted_hosts="127.0.0.1")
        return TestClient(app, base_url=ORIGIN, client=(client_ip, 50000))

    def test_pages_assets_demo_and_readiness(self):
        with self.open_ui(lambda r: httpx.Response(200, json=CONTEXT), demo=True) as client:
            home = client.get("/ui")
            self.assertIn('hx-post="https://testserver/ui/guest/search"', home.text)
            self.assertNotIn("desk-ask-panel", home.text)
            self.assertIn("업무톡 도움말", home.text)
            demo = client.get("/ui/demo").text
            self.assertIn('id="login-form" data-auth-view="login" method="post"', demo)
            demo_login = demo.split('id="login-form"', 1)[1].split("</form>", 1)[0]
            self.assertIn('id="demo-login-password"', demo_login)
            self.assertNotIn("name=", demo_login)
            self.assertIn('id="application-verification" method="post"', demo)
            self.assertNotIn('name="password" type="password" value=', demo)
            for path in ("js/htmx.min.js", "css/upmutok.css", "images/question-desk-favicon.png"):
                self.assertEqual(client.get(f"/ui/static/{path}").status_code, 200)
            self.assertEqual(client.get("/readyz").status_code, 200)
        with self.open_ui(lambda r: httpx.Response(200, json=CONTEXT)) as client:
            self.assertEqual(client.get("/ui/demo").status_code, 404)
            self.assertNotIn("화면 시연", client.get("/ui").text)

    def test_guest_search_drops_credentials_and_stays_public_on_pagination(self):
        forwarded = []

        def handle(request):
            self.assertEqual(request.url.path, "/api/v1/search/documents")
            forwarded.append((request.headers.get("Cookie"), request.headers.get("Authorization")))
            return httpx.Response(200, json={
                "total": 1, "status": {}, "documents": [], "reference_templates": [],
                "reference_cases": [], "term_cards": [], "notices": [], "next_cursor": "fixture-cursor",
            })

        session = f"{SESSION_COOKIE}=fixture-session"
        headers = {**HX, "Cookie": session, "Authorization": "Bearer fixture"}
        with self.open_ui(handle) as client:
            public = client.post("/ui/guest/search", data={"query": "프로젝트"}, headers=headers)
            normal = client.post("/ui/search", data={"query": "프로젝트"}, headers=headers)
        self.assertEqual((public.status_code, normal.status_code), (200, 200))
        self.assertIn('hx-post="https://testserver/ui/guest/search"', public.text)
        self.assertIn('hx-post="https://testserver/ui/search"', normal.text)
        self.assertEqual(forwarded, [(None, None), (session, "Bearer fixture")])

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
                self.assertEqual(client.get("/ui/static/login/login.js").status_code, 200)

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

    def test_public_search_with_no_matches_keeps_access_notice(self):
        for fallback in (False, True):
            def handle(request):
                self.assertNotIn("Cookie", request.headers)
                return httpx.Response(200, json={
                    "total": 0, "status": {"is_fallback": fallback}, "documents": [],
                    "reference_templates": [], "reference_cases": [], "term_cards": [],
                    "notices": [{"kind": "discoverable", "title": "<문서>", "dept_name": "인사팀",
                                 "text": "협조전 제출"}],
                })

            with self.subTest(fallback=fallback), self.open_ui(handle) as client:
                fragment = client.post("/ui/search", data={"query": "출장"}, headers=HX)
                self.assertEqual(fragment.status_code, 200)
                self.assertIn("0건", fragment.text)
                self.assertIn("협조전 제출", fragment.text)
                self.assertIn("&lt;문서&gt;", fragment.text)
                self.assertEqual("일부 검색 기능에 제한" in fragment.text, fallback)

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


    def test_scoped_questions_forward_document_ids_and_handle_expired_session(self):
        def handle(request):
            self.assertEqual(request.url.path, "/api/v1/qa/answers")
            self.assertEqual(json.loads(request.content), {"question": "Q", "doc_ids": ["A", "B"]})
            status = 403 if request.headers.get("Cookie") == f"{SESSION_COOKIE}=employee" else 401
            return error(request, status, "DENIED", "Test denial")

        with patch.dict(os.environ, {"WEB_LOCAL_LOGIN_ENABLED": "true"}), self.open_ui(handle) as client:
            data = {"question": "Q", "doc_ids": ["A", "B"]}
            normal = client.post("/ui/qa", data=data, headers={"Origin": ORIGIN}, follow_redirects=False)
            fragment = client.post("/ui/qa", data=data, headers=HX, follow_redirects=False)
            denied = client.post("/ui/qa", data=data, headers={**HX, "Cookie": f"{SESSION_COOKIE}=employee"})
            self.assertEqual((normal.status_code, normal.headers["Location"]), (303, "/login"))
            self.assertEqual((fragment.status_code, fragment.headers["HX-Redirect"], fragment.content), (204, "/login", b""))
            self.assertEqual(fragment.headers["Cache-Control"], "private, no-store")
            self.assertEqual(denied.status_code, 403)
            self.assertNotIn("HX-Redirect", denied.headers)

    def test_account_pages_and_navigation_follow_app_session_role(self):
        def handle(request):
            path = request.url.path
            role = request.headers.get("Cookie", "").partition("=")[2]
            if path == "/api/v1/ui/context":
                return httpx.Response(200, json={**CONTEXT, "authenticated": bool(role)})
            if path == "/api/v1/auth/me":
                if not role:
                    return error(request, 401, "UNAUTHENTICATED", "No session")
                return httpx.Response(200, json={"role": role, "name": "Fixture <operator>", "can_approve_applications": role == "admin", **WRITABLE_ACCOUNTS})
            self.assertEqual(path, "/api/v1/auth/applications")
            self.assertEqual(role, "admin")
            return httpx.Response(200, json={"applications": [
                {"name": "Pending <user>", "login_id": "fixture", "requested_dept_code": "HR",
                 "user_id": "00000000-0000-0000-0000-000000000021"},
            ]})

        paths = ["/account-registration/team", "/account-registration/admin"]
        with patch.dict(os.environ, {"WEB_LOCAL_LOGIN_ENABLED": "true"}), self.open_ui(handle) as client:
            self.assertEqual([client.get(path, follow_redirects=False).status_code for path in paths], [303, 303])
            for role, expected in (("employee", [403, 403]), ("dept_manager", [200, 403]), ("admin", [403, 200])):
                with self.subTest(role=role):
                    headers = {"Cookie": f"{SESSION_COOKIE}={role}"}
                    home = client.get("/ui", headers=headers)
                    self.assertIn("Fixture &lt;operator&gt;", home.text)
                    for path, code in zip(paths, expected, strict=True):
                        result = client.get(path, headers=headers)
                        self.assertEqual(result.status_code, code)
                        self.assertEqual(path in home.text, code == 200)
                        self.assertEqual(result.headers["Cache-Control"], "private, no-store")
                        if code == 200:
                            self.assertIn("<form", result.text)
                    if role == "admin":
                        self.assertIn("Pending &lt;user&gt;", result.text)

    def test_account_forms_use_verified_session_and_return_approval_waiting_receipt(self):
        team = "/account-registration/team"
        approval = "/account-registration/admin/00000000-0000-0000-0000-000000000021/approve"
        secret = "fixture-initial-only"
        calls = []

        def handle(request):
            role = request.headers.get("Cookie", "").partition("=")[2]
            if request.url.path == "/api/v1/auth/me":
                return httpx.Response(200, json={"role": role, "can_approve_applications": role == "admin", **WRITABLE_ACCOUNTS}) if role else error(
                    request, 401, "UNAUTHENTICATED", "No session",
                )
            self.assertEqual(request.headers["Origin"], ORIGIN)
            self.assertNotIn("Forwarded", request.headers)
            data = json.loads(request.content)
            calls.append((role, data, request.headers["X-Forwarded-For"]))
            if request.url.path.endswith("/approve"):
                self.assertEqual(role, "admin")
                return httpx.Response(200, json={"status": "active"})
            self.assertEqual(role, "dept_manager")
            return httpx.Response(201, json={"login_id": data["identifier"], "initial_password": secret})

        signup = {"identifier": "fixture", "name": "Fixture"}
        grant = {"dept_code": "HR", "role": "employee"}
        def headers(role, origin=ORIGIN):
            return {"Origin": origin, "Cookie": f"{SESSION_COOKIE}={role}"}

        forged = {"Forwarded": "for=192.0.2.99", "X-Forwarded-For": "192.0.2.99"}
        with patch.dict(os.environ, {"WEB_LOCAL_LOGIN_ENABLED": "true"}), self.open_ui(handle) as client:
            self.assertEqual(client.post(team, data=signup, headers=headers("employee")).status_code, 403)
            self.assertEqual(client.post(team, data=signup, headers=headers("dept_manager", "https://other.test")).status_code, 403)
            self.assertEqual(client.post(approval, data=grant, headers=headers("dept_manager")).status_code, 403)
            result = client.post(team, data=signup, headers={**headers("dept_manager"), **forged})
            self.assertEqual(result.status_code, 201)
            self.assertNotIn(secret, result.text)
            self.assertIn("관리자 승인 대기 중입니다", result.text)
            self.assertEqual(result.headers["Cache-Control"], "private, no-store")
            self.assertEqual(result.headers["Referrer-Policy"], "no-referrer")
            self.assertIn("default-src 'none'", result.headers["Content-Security-Policy"])
            self.assertNotIn("Set-Cookie", result.headers)
            self.assertNotIn(secret, client.get(team, headers=headers("dept_manager")).text)
        with patch.dict(os.environ, {"WEB_LOCAL_LOGIN_ENABLED": "true"}), self.open_ui(
            handle, client_ip="127.0.0.1",
        ) as client:
            approved = client.post(approval, data=grant, follow_redirects=False, headers={
                **headers("admin"), "X-Forwarded-For": "198.51.100.60", "Forwarded": forged["Forwarded"],
            })
            self.assertEqual((approved.status_code, approved.headers["Location"]), (303, "/account-registration/password-setup"))
            self.assertNotIn(secret, approved.text)
        self.assertEqual(calls, [("dept_manager", signup, "198.51.100.44"), ("admin", grant, "198.51.100.60")])

    def test_local_login_without_account_db_hides_navigation_and_blocks_direct_routes(self):
        self.check_account_management(available=False)

    def test_read_only_account_management_disables_forms_and_blocks_direct_writes(self):
        self.check_account_management(available=True)

    def check_account_management(self, *, available):
        user_id = "00000000-0000-0000-0000-000000000021"
        team = "/account-registration/team"
        approval = "/account-registration/admin"

        def handle(request):
            path = request.url.path
            role = request.headers["Cookie"].partition("=")[2]
            if path == "/api/v1/ui/context":
                return httpx.Response(200, json={**CONTEXT, "authenticated": True})
            if path == "/api/v1/auth/me":
                return httpx.Response(200, json={"role": role, "name": "Fixture",
                                                 "account_management_available": available,
                                                 "can_approve_applications": available and role == "admin",
                                                 "account_writes_enabled": False})
            self.assertTrue(available)
            self.assertEqual((request.method, path, role), ("GET", "/api/v1/auth/applications", "admin"))
            return httpx.Response(200, json={"applications": [
                {"name": "Applicant", "login_id": "fixture", "requested_dept_code": "HR", "user_id": user_id},
            ]})

        actions = (
            ("dept_manager", team, team, {"identifier": "fixture", "name": "Fixture"}),
            ("admin", approval, f"{approval}/{user_id}/approve", {"dept_code": "HR", "role": "employee"}),
        )
        with patch.dict(os.environ, {"WEB_LOCAL_LOGIN_ENABLED": "true"}), self.open_ui(handle) as client:
            for role, page, path, form in actions:
                with self.subTest(role=role, available=available):
                    headers = {"Origin": ORIGIN, "Cookie": f"{SESSION_COOKIE}={role}"}
                    home = client.get("/ui", headers=headers)
                    self.assertIn("로그아웃", home.text)
                    self.assertEqual(page in home.text, available)
                    accounts = client.get(page, headers=headers)
                    self.assertEqual(accounts.status_code, 200 if available else 404)
                    if available:
                        self.assertIn('type="submit" disabled', accounts.text)
                        self.assertIn("활성화 정책 승인 후", accounts.text)
                    post = client.post(path, data=form, headers=headers)
                    self.assertEqual(post.status_code, 409 if available else 404)

    def test_web_rejects_wildcard_proxy_trust(self):
        with patch.dict(os.environ, {"FORWARDED_ALLOW_IPS": "*"}), self.assertRaisesRegex(
            RuntimeError, "only explicit proxy IP",
        ):
            create_app(api_origin="https://app.test", public_origin=ORIGIN)



    def test_setup_link_response_is_private_and_only_issued_once(self):
        token = "T" * 43
        user_id = "00000000-0000-0000-0000-000000000021"
        setup = "/account-registration/password-setup"

        def handle(request):
            if request.url.path == "/api/v1/auth/me":
                return httpx.Response(200, json={"role": "dept_manager", **WRITABLE_ACCOUNTS})
            if request.url.path == "/api/v1/auth/applications/password-setup":
                return httpx.Response(200, json={"accounts": []})
            self.assertEqual(request.headers["Origin"], ORIGIN)
            self.assertNotIn(token, str(request.url))
            return httpx.Response(201, json={"token": token, "expires_at": "2026-12-09T02:00:00Z"})

        with patch.dict(os.environ, {"WEB_LOCAL_LOGIN_ENABLED": "true"}), self.open_ui(handle) as client:
            page = client.get("/password-setup")
            self.assertIn('id="setup-form"', page.text)
            self.assertNotIn("fonts.googleapis.com", page.text)
            self.assertEqual(page.headers["Referrer-Policy"], "no-referrer")
            self.assertIn("connect-src 'self'", page.headers["Content-Security-Policy"])
            headers = {"Origin": ORIGIN, "Cookie": f"{SESSION_COOKIE}=dept_manager"}
            issued = client.post(f"{setup}/{user_id}/issue", data={}, headers={
                **headers, "Content-Type": "application/x-www-form-urlencoded",
            })
            self.assertEqual(issued.status_code, 201)
            self.assertIn(f"{ORIGIN}/password-setup#{token}", issued.text)
            self.assertNotIn(token, client.get(setup, headers=headers).text)
            self.assertIn("비밀번호 설정이 완료되었습니다", client.get("/login?setup=complete").text)



    def test_hr_manager_reviews_applications_and_assigns_departments(self):
        approval = "/account-registration/admin"
        user_id = "00000000-0000-0000-0000-000000000021"
        seen = []

        def handle(request):
            path = request.url.path
            if path == "/api/v1/ui/context":
                return httpx.Response(200, json={**CONTEXT, "authenticated": True})
            if path == "/api/v1/auth/me":
                return httpx.Response(200, json={"role": "dept_manager", "dept_code": "HR",
                                                "can_approve_applications": True, **WRITABLE_ACCOUNTS})
            if path == "/api/v1/auth/applications":
                return httpx.Response(200, json={"applications": [
                    {"name": "HR applicant", "login_id": "hr-fixture", "requested_dept_code": "HR",
                     "user_id": user_id},
                ]})
            self.assertIn(path, (f"/api/v1/auth/applications/{user_id}/approve", f"/api/v1/auth/applications/{user_id}/review"))
            seen.append(json.loads(request.content))
            return httpx.Response(200, json={"status": "password_setup_pending"})

        headers = {"Origin": ORIGIN, "Cookie": f"{SESSION_COOKIE}=hr-manager"}
        with patch.dict(os.environ, {"WEB_LOCAL_LOGIN_ENABLED": "true"}), self.open_ui(handle) as client:
            home = client.get("/ui", headers=headers)
            self.assertIn(approval, home.text)
            self.assertIn("/account-registration/team", home.text)
            page = client.get(approval, headers=headers)
            self.assertIn("HR applicant", page.text)
            self.assertIn('<select name="dept_code"', page.text)
            self.assertIn("보완 요청", page.text)
            self.assertIn("거절", page.text)
            self.assertNotIn('<option value="admin">', page.text)
            self.assertNotIn('<option value="dept_manager">', page.text)
            response = client.post(f"{approval}/{user_id}/approve", headers=headers,
                                   data={"dept_code": "HR", "role": "employee"}, follow_redirects=False)
            self.assertEqual(response.status_code, 303)
            reviewed = client.post(f"{approval}/{user_id}/review", headers=headers,
                                   data={"decision": "request_revision", "reason": "부서 정보 확인"},
                                   follow_redirects=False)
            self.assertEqual((reviewed.status_code, reviewed.headers["Location"]), (303, approval))
            assigned = client.post(f"{approval}/{user_id}/approve", headers=headers,
                                   data={"dept_code": "IT", "role": "new_hire"}, follow_redirects=False)
            self.assertEqual(assigned.headers["Location"], approval + "?result=approved")
            self.assertIn("가입을 승인했습니다", client.get(assigned.headers["Location"], headers=headers).text)
        self.assertEqual(seen, [{"dept_code": "HR", "role": "employee"},
                                {"decision": "request_revision", "reason": "부서 정보 확인"},
                                {"dept_code": "IT", "role": "new_hire"}])


if __name__ == "__main__":
    unittest.main()
