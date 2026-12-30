"""Production-wiring tests for 업무톡 Enterprise v10.0 WEB01 application."""
import json
import os
from pathlib import Path
import re
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
import httpx

from ui.api_client import SESSION_COOKIE
from ui.main import create_app

ORIGIN = "https://testserver"
HX = {"Origin": ORIGIN, "HX-Request": "true"}
CONTEXT = {"departments": {"HR": "인사팀", "OPS": "경영운영팀"}, "account_dept": "OPS"}
UI_DIR = Path(__file__).resolve().parents[3] / "apps" / "ui"


class UiV10ProductionTests(unittest.TestCase):
    def make_client(self, app_handler, pipe_handler=None, *, local_login=True, extra_env=None):
        env = {"WEB_LOCAL_LOGIN_ENABLED": "true" if local_login else "false", **(extra_env or {})}
        self._patch = patch.dict(os.environ, env)
        self._patch.start()
        self.addCleanup(self._patch.stop)
        app = create_app(
            api_origin="https://app.test",
            pipe_origin="https://pipe.test" if pipe_handler else None,
            public_origin=ORIGIN,
            transport=httpx.MockTransport(app_handler),
            pipe_transport=httpx.MockTransport(pipe_handler) if pipe_handler else None,
        )
        client = TestClient(app, base_url=ORIGIN, client=("198.51.100.44", 50000))
        client.__enter__()
        self.addCleanup(client.__exit__, None, None, None)
        return client

    def test_groupware_local_sessions_and_role_menus(self):
        roles = {"emp": "employee", "manager": "dept_manager", "root": "admin"}

        def handle(request):
            session = next((key for key in roles if request.headers.get("Cookie") == f"{SESSION_COOKIE}={key}"), None)
            if request.url.path == "/api/v1/ui/context":
                return httpx.Response(200, json={**CONTEXT, "authenticated": bool(session)})
            self.assertEqual(request.url.path, "/api/v1/auth/me")
            return httpx.Response(200, json={"name": "테스트 사용자", "role": roles[session]})

        client = self.make_client(handle)
        login = client.get("/login")
        self.assertEqual(login.status_code, 200)
        self.assertIn('data-success-url="/ui/groupware"', login.text)
        for asset in ("login/ui.css", "login/login.js", "login/local-auth.js", "login/session.js"):
            self.assertEqual(client.get("/ui/static/" + asset).status_code, 200)

        for session, menu in ((None, None), ("emp", None), ("manager", "부서 관리"),
                              ("root", "전사 문서 검수"), ("expired", None)):
            with self.subTest(session=session):
                headers = {"Cookie": f"{SESSION_COOKIE}={session}"} if session else {}
                page = client.get("/ui/groupware", headers=headers)
                self.assertEqual(page.status_code, 200)
                self.assertIn("no-store", page.headers["Cache-Control"])
                signed_in = session in roles
                self.assertEqual("테스트 사용자" in page.text, signed_in)
                self.assertEqual('id="ui-logout"' in page.text, signed_in)
                self.assertEqual("임직원 로그인" in page.text, not signed_in)
                for label in ("부서 관리", "전사 문서 검수"):
                    self.assertEqual(f">{label}</a>" in page.text, menu == label)

    def test_guest_portal_and_empty_login(self):
        seen_cookies = []

        def handle(request):
            if request.url.path == "/api/v1/ui/context":
                return httpx.Response(200, json={**CONTEXT, "authenticated": False})
            if request.url.path == "/api/v1/search/documents":
                seen_cookies.append(request.headers.get("Cookie"))
                return httpx.Response(200, json={
                    "total": 1, "status": {"is_fallback": False},
                    "documents": [{
                        "doc_id": "IT-PUB-001", "title": "회사 소개서", "doc_type": "ojt_guide",
                        "dept_name": "전사 공통", "effective_from": "2026-01-01", "doc_version": "v1.0",
                        "snippets": [{"chunk_id": "c1", "section_path": "제1장", "text": "회사 비전 안내"}],
                    }],
                    "reference_templates": [], "reference_cases": [], "term_cards": [], "notices": [],
                })
            if request.url.path == "/api/v1/ojt/questions":
                return httpx.Response(200, json={"audience": "public", "dept_code": None, "questions": ["회사 소개 알려주세요"], "trace_id": "o1"})
            return httpx.Response(404, json={"error": {"code": "NOT_FOUND", "message": "not found", "trace_id": "t1"}})

        client = self.make_client(handle, extra_env={
            "WEB_DEMO_ENABLED": "true",
        })
        self.assertEqual(client.get("/ui/demo").status_code, 404)
        home = client.get("/ui")
        self.assertEqual(home.status_code, 200)
        self.assertIn("공개 문서 검색", home.text)
        self.assertIn('class="portal-grid"', home.text)
        for tile_key in ("bi", "company", "recruit", "privacy", "ethics", "forms", "partner", "ci", "faq"):
            self.assertIn(f'data-static-tile="{tile_key}"', home.text)
        self.assertIn('id="guest-static-viewer"', home.text)
        self.assertNotIn('portal-tile" data-quick-query=', home.text)
        self.assertNotIn("브랜드 가이드</button>", home.text)
        self.assertNotIn("자주 묻는 질문</button>", home.text)
        self.assertIn('href="https://testserver/login"', home.text)
        self.assertIn('href="https://testserver/login?tab=signup"', home.text)
        self.assertNotIn("D급", home.text)

        # Guest dedicated route strips session cookies so only PUBLIC (D-grade) docs are searched
        guest_page = client.get("/ui/guest", headers={"Cookie": f"{SESSION_COOKIE}=emp"})
        self.assertEqual(guest_page.status_code, 200)
        self.assertIn("회사 소개서", guest_page.text)
        guest_search = client.post("/ui/guest/search", data={"query": "회사"}, headers={**HX, "Cookie": f"{SESSION_COOKIE}=emp"})
        self.assertEqual(guest_search.status_code, 200)
        self.assertIn("회사 소개서", guest_search.text)
        self.assertIn("data-static-home", guest_search.text)
        self.assertNotIn("이 문서로 AI 질문", guest_search.text)
        self.assertTrue(all(c is None for c in seen_cookies))

        # Login inputs are always empty (no default prefill) + signup tab + receipt modal
        login = client.get("/login")
        self.assertEqual(login.status_code, 200)
        self.assertIn('id="identifier" name="identifier" type="text" value=""', login.text)
        self.assertIn('id="password" name="password" type="password" value=""', login.text)
        self.assertIn('data-auth-tab="signup"', login.text)
        self.assertIn('id="signup-receipt-modal"', login.text)
        self.assertNotIn('id="application-status-mode"', login.text)
        self.assertNotIn("로그인 상태 유지", login.text)
        self.assertIn('type="submit" disabled', login.text)
        self.assertIn("no-store", login.headers["Cache-Control"])

    def test_application_status_requires_login_and_explicit_proxy_opt_in(self):
        for login, enabled in ((True, "true"), (True, "false"), (False, "true")):
            with self.subTest(login=login, status=enabled):
                client = self.make_client(lambda _: self.fail("No APP calls when rendering login"),
                                          local_login=login, extra_env={"WEB_APPLICATION_STATUS_ENABLED": enabled})
                response = client.get("/login?next=https://example.invalid")
                self.assertEqual(response.status_code, 200 if login else 404)
                self.assertEqual('id="application-status-mode"' in response.text, login and enabled == "true")
                self.assertNotIn("example.invalid", response.text)

    def test_archive_search_and_feedback_submission(self):
        seen = []

        def handle(request):
            seen.append((request.method, request.url.path))
            if request.url.path == "/api/v1/search/documents":
                return httpx.Response(200, json={
                    "total": 0, "status": {"is_fallback": False}, "documents": [],
                    "reference_templates": [], "reference_cases": [], "term_cards": [], "notices": [],
                })
            if request.url.path == "/api/v1/search/archive":
                return httpx.Response(200, json={
                    "results": [{
                        "doc_id": "DOC-OLD-1", "title": "출장비 규정", "doc_type": "official_policy",
                        "doc_version": "v2.0", "version_status": "archived", "is_current": False,
                        "effective_from": "2025-01-01", "effective_to": "2026-06-30",
                        "snippet": "구 버전 영수증 안내",
                    }],
                    "status": {"is_fallback": False}, "trace_id": "arch-1",
                })
            if request.url.path == "/api/v1/feedback":
                body = json.loads(request.content)
                self.assertEqual(body["feedback_type"], "error_report")
                self.assertEqual(body["cited_chunk_ids"], ["c1"])
                return httpx.Response(201, json={
                    "feedback_id": "00000000-0000-0000-0000-000000000099", "warnings": [], "trace_id": "fb-1",
                })
            return httpx.Response(200, json={**CONTEXT, "authenticated": True})

        client = self.make_client(handle)
        res = client.post("/ui/search", data={"query": "출장비", "include_archive": "true"}, headers=HX)
        self.assertEqual(res.status_code, 200)
        self.assertIn("이전 자료 (아카이브)", res.text)
        self.assertIn("구 버전 영수증 안내", res.text)

        fb = client.post(
            "/ui/feedback",
            data={"feedback_type": "error_report", "question": "출장비 기한", "comment": "30일로 보강 필요", "cited_chunk_ids": "c1"},
            headers={**HX, "Cookie": f"{SESSION_COOKIE}=emp"},
        )
        self.assertEqual(fb.status_code, 200)
        self.assertIn("피드백이 접수되었습니다", fb.text)

    def test_protected_workflows_close_when_local_login_is_disabled(self):
        def no_upstream(request):
            self.fail(f"Protected route reached an upstream: {request.url.path}")

        client = self.make_client(no_upstream, local_login=False)
        job = "00000000-0000-0000-0000-000000000111"
        for path in ("/ui/manager", "/ui/admin/documents", "/ui/documents/new", f"/ui/documents/jobs/{job}"):
            with self.subTest(path=path):
                self.assertEqual(client.get(path, follow_redirects=False).status_code, 404)

    def test_pipe_never_falls_back_to_app_origin(self):
        def app_handle(request):
            if request.url.path == "/api/v1/ui/context":
                return httpx.Response(200, json={**CONTEXT, "authenticated": True})
            if request.url.path == "/api/v1/auth/me":
                return httpx.Response(200, json={"role": "dept_manager"})
            self.fail(f"PIPE request reached the APP origin: {request.url.path}")

        client = self.make_client(app_handle)
        job = "00000000-0000-0000-0000-000000000111"
        page = client.get("/ui/documents/new")
        self.assertIn('class="btn btn-primary btn-lg" disabled', page.text)
        self.assertIn("문서 등록 서비스에 연결할 수 없습니다", page.text)
        self.assertEqual(client.get(f"/ui/documents/jobs/{job}").status_code, 503)

    def test_unreachable_pipe_disables_compose_without_bypassing_permissions(self):
        pipe_calls = []

        def app_handle(request):
            role = request.headers.get("Cookie", "").partition("=")[2]
            if request.url.path == "/api/v1/ui/context":
                return httpx.Response(200, json={**CONTEXT, "authenticated": bool(role)})
            if request.url.path == "/api/v1/auth/me":
                return httpx.Response(200, json={"role": role})
            self.fail(f"Unexpected APP request: {request.url.path}")

        def unreachable(request):
            pipe_calls.append((request.method, request.url.path))
            raise httpx.ConnectError("fixture connection refused", request=request)

        client = self.make_client(app_handle, unreachable)
        form = {"title": "격리 문서", "body": "합성 본문", "dept_owner": "OPS", "allowed_depts": "ALL_EMP"}
        for role, expected in (("dept_manager", 503), ("employee", 403), ("", 303)):
            headers = {"Origin": ORIGIN}
            if role:
                headers["Cookie"] = f"{SESSION_COOKIE}={role}"
                page = client.get("/ui/documents/new", headers=headers)
                self.assertIn('class="btn btn-primary btn-lg" disabled', page.text)
            result = client.post("/ui/documents/upload", data=form, headers=headers, follow_redirects=False)
            self.assertEqual(result.status_code, expected)
        self.assertEqual(pipe_calls, [("GET", "/healthz"), ("POST", "/admin/v1/ingestion/uploads")])

    def test_live_document_compose_upload_and_job_polling(self):
        pipe_calls = []

        def app_handle(request):
            if request.url.path == "/api/v1/ui/context":
                return httpx.Response(200, json={**CONTEXT, "authenticated": True})
            if request.url.path == "/api/v1/auth/me":
                return httpx.Response(200, json={"role": "dept_manager", "name": "정현우 팀장", "account_management_available": True})
            return httpx.Response(404, json={"error": {"code": "NOT_FOUND", "message": "not found", "trace_id": "t"}})

        def pipe_handle(request):
            pipe_calls.append((request.method, request.url.path))
            if request.method == "GET" and request.url.path == "/healthz":
                self.assertNotIn("cookie", request.headers)
                self.assertNotIn("authorization", request.headers)
                return httpx.Response(200, json={"status": "ok"})
            if request.method == "POST" and request.url.path == "/admin/v1/ingestion/uploads":
                self.assertIn("multipart/form-data", request.headers["content-type"])
                return httpx.Response(202, json={
                    "job_id": "00000000-0000-0000-0000-000000000111",
                    "status": "accepted",
                    "doc_id": "IT-OPS-009",
                    "warnings": [],
                    "trace_id": "adm-1",
                })
            if request.method == "GET" and request.url.path == "/admin/v1/ingestion/uploads/00000000-0000-0000-0000-000000000111":
                return httpx.Response(200, json={
                    "job_id": "00000000-0000-0000-0000-000000000111",
                    "status": "published",
                    "doc_id": "IT-OPS-009",
                    "warnings": [],
                    "errors": [],
                })
            return httpx.Response(404, json={"error": {"code": "NOT_FOUND", "message": "missing", "trace_id": "p"}})

        client = self.make_client(app_handle, pipe_handle)
        headers = {**HX, "Cookie": f"{SESSION_COOKIE}=mgr"}
        page = client.get("/ui/documents/new", headers={"Cookie": f"{SESSION_COOKIE}=mgr"})
        self.assertEqual(page.status_code, 200)
        self.assertIn("문서 등록 요청", page.text)
        self.assertNotIn('class="btn btn-primary btn-lg" disabled', page.text)
        self.assertIn('id="obsidian-editor"', page.text)
        self.assertIn('data-compose-preview="live"', page.text)
        self.assertIn('data-compose-preview="split"', page.text)
        self.assertIn('id="compose-editor-stats"', page.text)

        up = client.post("/ui/documents/upload", data={
            "submit_kind": "compose", "mode": "new", "title": "온보딩 가이드", "body": "신입 온보딩 절차 본문입니다.",
            "doc_type": "ojt_guide", "dept_owner": "OPS", "allowed_depts": "ALL", "security_level": "C",
            "effective_from": "2026-12-10",
        }, headers=headers)
        self.assertEqual(up.status_code, 200)
        self.assertIn("IT-OPS-009", up.text)
        self.assertIn("hx-get=", up.text)

        st = client.get("/ui/documents/jobs/00000000-0000-0000-0000-000000000111", headers=headers)
        self.assertEqual(st.status_code, 200)
        self.assertIn("게시 완료", st.text)
        self.assertEqual(pipe_calls, [
            ("GET", "/healthz"),
            ("POST", "/admin/v1/ingestion/uploads"),
            ("GET", "/admin/v1/ingestion/uploads/00000000-0000-0000-0000-000000000111"),
        ])

    def test_manager_and_admin_real_routes_and_role_guards(self):
        vid = "00000000-0000-0000-0000-000000000222"
        doc_item = {
            "doc_id": "IT-OPS-001", "title": "출장비 규정", "doc_type": "official_policy",
            "dept_owner": "OPS", "security_level": "A", "allowed_depts": ["ALL"],
            "is_discoverable": True, "state": "review_new",
            "current": {"version_id": vid, "doc_version": "v2.1", "effective_from": "2026-07-01", "effective_to": None},
            "pending": {"version_id": vid, "doc_version": "v2.2", "review_reason": "low_confidence", "recommended_dept_owner": "OPS", "effective_from": "2026-12-28", "uploaded_at": "2026-12-10T09:00:00+09:00", "can_approve": True},
            "review_reason": "low_confidence", "last_verified_at": None, "verify_due_on": None,
            "flags": {"expiring": False, "unverified": False}, "abandoned_at": None, "updated_at": "2026-12-10T09:00:00+09:00",
        }
        mutations = []

        def handle(request):
            role = request.headers.get("Cookie", "").partition("=")[2]
            p = request.url.path
            if p == "/api/v1/ui/context":
                return httpx.Response(200, json={**CONTEXT, "authenticated": bool(role)})
            if p == "/api/v1/auth/me":
                return httpx.Response(200, json={"role": role, "name": f"{role}-user", "account_management_available": True, "account_writes_enabled": True})
            if p == "/api/v1/ojt/questions":
                return httpx.Response(200, json={"audience": "department", "dept_code": "OPS", "questions": ["출장비 서류?"], "trace_id": "o1"})
            if p == "/admin/v1/documents":
                return httpx.Response(200, json={"documents": [doc_item], "trace_id": "d1"})
            if p == "/admin/v1/documents/IT-OPS-001":
                return httpx.Response(200, json={**doc_item, "versions": [], "restore_job": None, "trace_id": "d2"})
            if p == f"/admin/v1/documents/IT-OPS-001/versions/{vid}/diff":
                return httpx.Response(200, json={
                    "doc_id": "IT-OPS-001", "base": {"version_id": vid, "doc_version": "v2.1"},
                    "target": {"version_id": vid, "doc_version": "v2.2"},
                    "frontmatter": {"dept_owner": "OPS", "allowed_depts": ["ALL"], "security_level": "A", "effective_from": "2026-12-28", "review_reason": "low_confidence"},
                    "hunks": [{"op": "delete", "text": "기존 구두 확인"}, {"op": "insert", "text": "30일 이내 증빙 첨부"}],
                    "trace_id": "df1",
                })
            if p == "/admin/v1/feedback":
                return httpx.Response(200, json={"feedback": [{
                    "feedback_id": vid, "created_at": "2026-12-10T09:00:00+09:00", "feedback_type": "error_report",
                    "review_status": "open", "reporter": {"user_id": None, "name": "박서윤", "dept_code": "OPS"},
                    "question": "법인카드 기한?", "comment": "보완 필요", "cited": [], "resolved_by": None,
                    "resolved_at": None, "resolution_note": None, "is_golden_candidate": True, "golden_candidate_at": None,
                }], "next_cursor": None, "trace_id": "fb1"})
            if p == "/admin/v1/packs":
                return httpx.Response(200, json={"active_pack": "it_service", "available_packs": ["it_service", "retail"], "status": "synced", "sync_details": {"app": "synced", "pipe": "synced"}, "trace_id": "pk1"})
            if request.method in ("POST", "PUT", "PATCH"):
                mutations.append((request.method, p, json.loads(request.content)))
                if p.endswith("/approve"):
                    return httpx.Response(202, json={"job_id": vid, "status_url": "/x", "warnings": [], "trace_id": "a1"})
                return httpx.Response(200, json={"ok": True, "trace_id": "m1"})
            return httpx.Response(404, json={"error": {"code": "NOT_FOUND", "message": "not found", "trace_id": "x"}})

        client = self.make_client(handle)
        emp = {"Cookie": f"{SESSION_COOKIE}=employee"}
        mgr = {"Cookie": f"{SESSION_COOKIE}=dept_manager", "Origin": ORIGIN}
        adm = {"Cookie": f"{SESSION_COOKIE}=admin", "Origin": ORIGIN}

        # Strict role enforcement
        self.assertEqual(client.get("/ui/manager", headers=emp).status_code, 403)
        self.assertEqual(client.get("/ui/admin/documents", headers=emp).status_code, 403)
        self.assertEqual(client.get("/ui/admin/settings", headers=mgr).status_code, 403)

        # Dept Manager views + OJT save
        self.assertIn("부서 보유 문서", client.get("/ui/manager", headers=mgr).text)
        self.assertIn("IT-OPS-001", client.get("/ui/manager/docs", headers=mgr).text)
        self.assertEqual(client.post("/ui/manager/ojt-questions", data={"dept_code": "OPS", "questions": "출장비 서류?"}, headers=mgr, follow_redirects=False).status_code, 303)

        # Admin review and feedback work; settings mutations require server-side reauthentication.
        rev = client.get("/ui/admin/documents", headers=adm)
        self.assertEqual(rev.status_code, 200)
        self.assertIn("기존 구두 확인", rev.text)
        self.assertIn("30일 이내 증빙 첨부", rev.text)
        self.assertEqual(client.post(f"/ui/admin/documents/IT-OPS-001/versions/{vid}/approve", data={"reason": "검수 완료"}, headers=adm, follow_redirects=False).status_code, 303)
        self.assertIn("법인카드 기한?", client.get("/ui/admin/feedback", headers=adm).text)
        self.assertIn('disabled title="Golden QA 승격 API 미구현"', client.get("/ui/admin/feedback", headers=adm).text)
        self.assertIn("it_service", client.get("/ui/admin/settings", headers=adm).text)
        change_pack = client.post("/ui/admin/settings/pack", data={"active_pack": "retail", "reason": "전환"}, headers=adm, follow_redirects=False)
        self.assertEqual(change_pack.status_code, 403)
        self.assertIn("REAUTH_REQUIRED", change_pack.text)
        self.assertEqual(change_pack.headers["Cache-Control"], "private, no-store")

        # Groupware + embed script + loading feedback attributes + expand handoff (no duplicate 전체 화면 links)
        gw = client.get("/ui/groupware", headers=emp)
        self.assertEqual(gw.status_code, 200)
        self.assertIn("업무톡에 규정 물어보기", gw.text)
        self.assertIn('id="gw-mode-hint"', gw.text)
        self.assertIn('data-loading-label="답변 중..."', gw.text)
        self.assertIn('hx-disabled-elt="find button[type=submit]"', gw.text)
        self.assertIn('id="gw-expand-workspace"', gw.text)
        self.assertNotIn("업무톡 전체 화면", gw.text)
        self.assertNotIn("전체 화면 ↗", gw.text)
        self.assertEqual(client.get("/ui/static/js/embed-widget.js").status_code, 200)

        # Admin OJT clickable 4-KPI + category-grouped unified status & inline editor
        ojt_page = client.get("/ui/admin/ojt", headers=adm)
        self.assertEqual(ojt_page.status_code, 200)
        self.assertIn('data-ojt-kpi="all"', ojt_page.text)
        self.assertIn('id="ojt-unified-workspace"', ojt_page.text)
        self.assertIn('id="ojt-category-list"', ojt_page.text)
        self.assertIn('id="admin-ojt-unified-form"', ojt_page.text)
        self.assertIn('id="ojt-items-table"', ojt_page.text)
        self.assertIn('id="ojt-total-badge"', ojt_page.text)
        self.assertIn("출장비 서류?", ojt_page.text)
        self.assertNotIn("공개 OJT 추천 질문 설정", ojt_page.text)
        self.assertNotIn("부서별 등록 건수 요약", ojt_page.text)

        paths = [m[1] for m in mutations]
        self.assertIn("/admin/v1/departments/OPS/ojt-questions", paths)
        self.assertIn(f"/admin/v1/documents/IT-OPS-001/versions/{vid}/approve", paths)
        self.assertNotIn("/admin/v1/packs/active", paths)

    def test_unimplemented_controls_are_disabled_by_default(self):
        def handle(request):
            role = request.headers.get("Cookie", "").partition("=")[2]
            p = request.url.path
            if p == "/api/v1/ui/context":
                return httpx.Response(200, json={**CONTEXT, "authenticated": bool(role)})
            if p == "/api/v1/auth/me":
                return httpx.Response(200, json={
                    "role": role, "name": f"{role}-user",
                    "account_management_available": True, "account_writes_enabled": True,
                })
            if p == "/api/v1/auth/applications":
                return httpx.Response(200, json={"applications": [{
                    "name": "김지민", "login_id": "jimin.kim", "requested_dept_code": "OPS",
                    "user_id": "00000000-0000-0000-0000-000000000033",
                }]})
            return httpx.Response(404, json={"error": {"code": "NOT_FOUND", "message": "미구현", "trace_id": "n1"}})

        client = self.make_client(handle)

        # 1. Guest: signup link opens /login?tab=signup where signup submit is disabled
        guest = client.get("/ui")
        self.assertIn('href="https://testserver/login?tab=signup"', guest.text)
        login_page = client.get("/login")
        self.assertIn('disabled title="자가 가입 신청 API 미구현', login_page.text)

        # 2. Employee: sees full compose/my-docs UI with submit & upload disabled, archive checkbox disabled
        emp = {"Cookie": f"{SESSION_COOKIE}=employee"}
        emp_home = client.get("/ui", headers=emp)
        self.assertIn("권한 제한", emp_home.text)
        self.assertIn('<input type="checkbox" disabled>', emp_home.text)
        self.assertIn('id="presearch-popular-docs"', emp_home.text)
        self.assertIn('id="desk-chat-scroll"', emp_home.text)
        self.assertIn('id="desk-new-chat-btn"', emp_home.text)
        self.assertIn('class="workspace-body desk-chat-stage"', emp_home.text)
        self.assertIn('id="feedback-modal"', emp_home.text)
        emp_comp = client.get("/ui/documents/new", headers=emp)
        self.assertIn('id="screen-my-docs"', emp_comp.text)
        self.assertIn('id="upload-modal"', emp_comp.text)
        self.assertIn('disabled title="PDF·Word·한글 파일 자동 변환은 백엔드 미구현입니다"', emp_comp.text)
        self.assertIn('class="btn btn-primary btn-lg" disabled', emp_comp.text)

        # 3. Dept Manager: extended nav disabled on default dev, unsaved fields disabled + Screen 16 sections rendered
        mgr = {"Cookie": f"{SESSION_COOKIE}=dept_manager"}
        mgr_reg = client.get("/account-registration/team", headers=mgr)
        self.assertIn('id="reg-title" disabled', mgr_reg.text)
        self.assertIn('disabled title="백엔드 입사일 저장 필드 연동 예정"', mgr_reg.text)
        self.assertIn('class="subtab-btn is-disabled"', mgr_reg.text)
        self.assertIn("소속 부서 구성원 목록", mgr_reg.text)

        # 4. Admin: account review and read-only settings remain visible.
        adm = {"Cookie": f"{SESSION_COOKIE}=admin"}
        adm_reg = client.get("/account-registration/admin", headers=adm)
        self.assertIn('id="account-reject-modal"', adm_reg.text)
        self.assertIn('disabled title="계정 거절·차단 API 미구현"', adm_reg.text)
        self.assertIn("전사 임직원 계정 현황", adm_reg.text)
        adm_set = client.get("/ui/admin/settings", headers=adm)
        self.assertIn("현재 업무 팩 설정은 조회만 가능합니다", adm_set.text)
        self.assertNotIn('id="settings-gate-form"', adm_set.text)
        self.assertNotIn('id="pack-switch-form"', adm_set.text)
        self.assertIn("부서 목록", adm_set.text)
        directory = adm_set.text.split('<section id="department-list"', 1)[1].split("</section>", 1)[0]
        self.assertIn("활성 상태 미연동", directory)
        self.assertNotIn('is-success">활성</span>', directory)

    def test_markdown_markers_and_nested_sidebar_subtabs(self):
        def handle(request):
            role = request.headers.get("Cookie", "").partition("=")[2]
            p = request.url.path
            if p == "/api/v1/ui/context":
                return httpx.Response(200, json={**CONTEXT, "authenticated": bool(role),
                    "workflow_capabilities": {"can_review": role in ("admin", "dept_manager")}})
            if p == "/api/v1/auth/me":
                return httpx.Response(200, json={
                    "role": role, "name": f"{role}-user",
                    "account_management_available": True, "account_writes_enabled": True,
                })
            if p == "/api/v1/documents/IT-HR-001":
                return httpx.Response(200, json={
                    "doc_id": "IT-HR-001", "doc_version": "v1.0", "doc_type": "official_policy",
                    "title": "출장비 규정", "dept_name": "인사팀", "effective_from": "2026-01-01",
                    "body": "## 제3조\n\n| 항목 | 한도 |\n| --- | ---: |\n| 숙박비 | **15만원** |",
                    "versions": [], "location": {"found": True, "text": "**15만원**"},
                })
            if p == "/api/v1/qa/answers":
                return httpx.Response(200, json={
                    "result": "answered", "trace_id": "qa-md", "status": {},
                    "answer": [{"text": "숙박비 한도는 **15만원**입니다.", "citations": ["c1"]}],
                    "evidence": [{
                        "doc_id": "IT-HR-001", "doc_version": "v1.0", "chunk_id": "c1",
                        "source_tier": 1, "doc_type": "official_policy", "title": "출장비 규정",
                        "clause_label": "제3조", "text": "- 숙박비: **15만원**\n- 식비: 5만원",
                    }],
                    "conflict_clauses": [], "notices": [],
                })
            return httpx.Response(404, json={"error": {"code": "NOT_FOUND", "message": "missing", "trace_id": "m1"}})

        client = self.make_client(handle, extra_env={"WEB_EXTENDED_API_ENABLED": "true"})
        mgr = {"Cookie": f"{SESSION_COOKIE}=dept_manager"}
        adm = {"Cookie": f"{SESSION_COOKIE}=admin"}

        # 1. Markdown markers on document viewer & QA answer
        doc = client.get("/ui/documents/IT-HR-001?chunk_id=c1", headers={**HX, **mgr})
        self.assertEqual(doc.status_code, 200)
        self.assertIn('class="ui-document-body md-body" data-markdown', doc.text)
        self.assertIn('<mark id="ui-citation" tabindex="-1">**15만원**</mark>', doc.text)

        qa = client.post("/ui/qa", data={"question": "숙박비 한도"}, headers={**HX, **mgr})
        self.assertEqual(qa.status_code, 200)
        self.assertIn('data-markdown="inline"', qa.text)
        self.assertIn('class="md-body md-compact" data-markdown', qa.text)

        # 2. Dept Manager sidebar nests 대시보드 / 부서 문서 / 팀원 등록 under collapsible 부서 관리
        mgr_home = client.get("/ui", headers=mgr)
        self.assertEqual(mgr_home.status_code, 200)
        self.assertNotIn('<span class="brand-role">', mgr_home.text)
        self.assertNotIn('id="gw-fab-wrap"', mgr_home.text)
        self.assertIn('data-nav-toggle="manager"', mgr_home.text)
        self.assertIn('aria-expanded="false"', mgr_home.text)
        self.assertIn('class="nav-sublist" aria-label="부서 관리 하위 메뉴" hidden', mgr_home.text)
        self.assertIn("<span>대시보드</span>", mgr_home.text)
        self.assertIn("<span>부서 문서</span>", mgr_home.text)
        self.assertIn("<span>팀원 등록</span>", mgr_home.text)
        self.assertNotIn('<span class="nav-item-label">팀원 등록</span>', mgr_home.text)

        mgr_reg = client.get("/account-registration/team", headers=mgr)
        self.assertEqual(mgr_reg.status_code, 200)
        self.assertIn('class="nav-group is-open" data-nav-group="manager"', mgr_reg.text)
        self.assertIn('class="nav-subitem is-active" href="https://testserver/account-registration/team"', mgr_reg.text)
        self.assertIn('id="gw-fab-wrap"', mgr_reg.text)

        # 3. Admin sidebar nests 피드백 검수 / 계정 관리 / OJT 추천 질문 under collapsible 피드백 · 계정 관리
        adm_home = client.get("/ui", headers=adm)
        self.assertEqual(adm_home.status_code, 200)
        self.assertNotIn('<span class="brand-role">', adm_home.text)
        self.assertNotIn('id="gw-fab-wrap"', adm_home.text)
        self.assertIn('data-nav-toggle="admin_ops"', adm_home.text)
        self.assertIn('class="nav-sublist" aria-label="피드백·계정 관리 하위 메뉴" hidden', adm_home.text)

        # 4. Non-search workspace screens render the real-time floating 업무톡 assistant (AI Chat default!)
        for path in ("/ui/documents/new", "/ui/manager", "/ui/admin/documents", "/ui/admin/feedback", "/ui/admin/ojt"):
            hdrs = mgr if path == "/ui/manager" else adm
            resp = client.get(path, headers=hdrs)
            self.assertEqual(resp.status_code, 200)
            self.assertIn('id="gw-fab-wrap"', resp.text, f"Missing floating assistant on {path}")
            self.assertIn('data-default-mode="ask"', resp.text, f"Workspace assistant must default to AI Chat on {path}")
            self.assertIn("htmx.min.js?v=", resp.text, f"Missing htmx on {path}")
            self.assertIn("ui.js?v=", resp.text, f"Missing cache-busted ui.js on {path}")
        self.assertIn("<span>피드백 검수</span>", adm_home.text)
        self.assertIn("<span>계정 관리</span>", adm_home.text)
        self.assertIn("<span>OJT 추천 질문</span>", adm_home.text)

    def test_no_internal_spec_jargon_in_live_templates(self):
        banned = [r"마크다운", r"\.md\b", r"\bSSE\b", r"청킹", r"임베딩", r"1차 등록", r"2차 승인", r"시연 시나리오", r"Role별 바로가기"]
        files = [
            UI_DIR / "templates" / "_sidebar.html",
            UI_DIR / "templates" / "_floating_assistant.html",
            UI_DIR / "templates" / "_doc_action_modals.html",
            UI_DIR / "templates" / "_feedback_modal.html",
            UI_DIR / "templates" / "_upload_modal.html",
            UI_DIR / "templates" / "_account_reject_modal.html",
            UI_DIR / "templates" / "live.html",
            UI_DIR / "templates" / "login.html",
            UI_DIR / "templates" / "_local_login.html",
            UI_DIR / "static" / "login" / "local-auth.js",
            UI_DIR / "static" / "login" / "session.js",
            UI_DIR / "templates" / "compose.html",
            UI_DIR / "templates" / "manager.html",
            UI_DIR / "templates" / "account-registration.html",
            UI_DIR / "templates" / "account-receipt.html",
            UI_DIR / "templates" / "admin_documents.html",
            UI_DIR / "templates" / "admin_ops.html",
            UI_DIR / "templates" / "admin_settings.html",
            UI_DIR / "templates" / "groupware.html",
            UI_DIR / "static" / "js" / "ui.js",
            UI_DIR / "static" / "js" / "embed-widget.js",
            UI_DIR / "static" / "login" / "login.js",
        ]
        for path in files:
            content = path.read_text(encoding="utf-8")
            for pattern in banned:
                self.assertIsNone(re.search(pattern, content), f"Banned pattern '{pattern}' found in {path.name}")

    def test_workflow_capabilities_compose_bugs_and_reviewer_ui(self):
        vid = "00000000-0000-0000-0000-000000000555"
        pipe_bodies = []

        def app_handle(request):
            role = request.headers.get("Cookie", "").partition("=")[2]
            p = request.url.path
            if p == "/api/v1/ui/context":
                caps_by_role = {
                    "employee": {
                        "can_upload": True, "can_review": False,
                        "allowed_doc_types": ["ojt_guide", "standard_template"],
                        "allowed_security_levels": ["C", "B"], "allowed_modes": ["new", "new_version"],
                        "own_dept_only": True, "always_requires_review": True,
                        "auto_publish_doc_types": [], "auto_publish_security_levels": [], "auto_publish_modes": [],
                    },
                    "designated": {
                        "can_upload": True, "can_review": True,
                        "allowed_doc_types": ["ojt_guide", "standard_template"],
                        "allowed_security_levels": ["C", "B"], "allowed_modes": ["new", "new_version"],
                        "own_dept_only": True, "always_requires_review": True,
                        "auto_publish_doc_types": [], "auto_publish_security_levels": [], "auto_publish_modes": [],
                    },
                    "designated_reject_only": {
                        "can_upload": True, "can_review": True,
                        "allowed_doc_types": ["ojt_guide", "standard_template"],
                        "allowed_security_levels": ["C", "B"], "allowed_modes": ["new", "new_version"],
                        "own_dept_only": True, "always_requires_review": True,
                        "auto_publish_doc_types": [], "auto_publish_security_levels": [], "auto_publish_modes": [],
                    },
                    "dept_manager": {
                        "can_upload": True, "can_review": True,
                        "allowed_doc_types": ["official_policy", "ojt_guide", "standard_template", "benchmark_reference"],
                        "allowed_security_levels": ["C", "B", "A"], "allowed_modes": ["new", "new_version"],
                        "own_dept_only": True, "always_requires_review": False,
                        "auto_publish_doc_types": ["ojt_guide", "standard_template"],
                        "auto_publish_security_levels": ["C", "B"], "auto_publish_modes": ["new", "new_version"],
                    },
                }
                return httpx.Response(200, json={
                    **CONTEXT, "authenticated": bool(role),
                    "workflow_capabilities": caps_by_role.get(role, {}),
                })
            if p == "/api/v1/auth/me":
                actual_role = "employee" if role in ("designated", "designated_reject_only") else role
                return httpx.Response(200, json={
                    "role": actual_role, "name": f"{role}-user",
                    "account_management_available": False, "account_writes_enabled": False,
                })
            doc_item = {
                "doc_id": "IT-OPS-701", "title": "부서장 작성 사규", "doc_type": "official_policy",
                "dept_owner": "OPS", "security_level": "C", "allowed_depts": ["ALL_EMP"],
                "is_discoverable": True, "state": "review_new", "current": None,
                "pending": {
                    "version_id": vid, "doc_version": "v1.0", "review_reason": "manual_review",
                    "recommended_dept_owner": "OPS", "effective_from": "2026-12-10",
                    "uploaded_at": "2026-12-10T09:00:00+09:00",
                    "can_approve": role not in ("dept_manager", "designated_reject_only"), "can_reject": True,
                },
                "review_reason": "manual_review", "last_verified_at": None, "verify_due_on": None,
                "flags": {"expiring": False, "unverified": False}, "abandoned_at": None, "updated_at": "2026-12-10T09:00:00+09:00",
            }
            if p == "/admin/v1/documents":
                return httpx.Response(200, json={"documents": [doc_item], "trace_id": "d1"})
            if p == "/admin/v1/documents/IT-OPS-701":
                return httpx.Response(200, json={**doc_item, "versions": [], "restore_job": None, "trace_id": "d2"})
            if p == f"/admin/v1/documents/IT-OPS-701/versions/{vid}/diff":
                return httpx.Response(200, json={
                    "doc_id": "IT-OPS-701", "base": None, "target": {"version_id": vid, "doc_version": "v1.0"},
                    "frontmatter": {"dept_owner": "OPS", "allowed_depts": ["ALL_EMP"], "security_level": "C",
                                    "effective_from": "2026-12-10", "review_reason": "manual_review"},
                    "hunks": [{"op": "insert", "text": "신규 내용"}], "trace_id": "df1",
                })
            if p == f"/admin/v1/documents/IT-OPS-701/versions/{vid}/approve":
                return httpx.Response(202, json={"job_id": vid, "status_url": "/x", "warnings": [], "trace_id": "a1"})
            return httpx.Response(404, json={"error": {"code": "NOT_FOUND", "message": "not found", "trace_id": "x"}})

        def pipe_handle(request):
            if request.method == "GET" and request.url.path == "/healthz":
                return httpx.Response(200, json={"status": "ok"})
            pipe_bodies.append(request.content.decode("utf-8", errors="replace"))
            return httpx.Response(202, json={
                "job_id": "00000000-0000-0000-0000-000000000777", "status": "accepted",
                "doc_id": "IT-OPS-702", "warnings": [], "trace_id": "adm-wf",
            })

        client = self.make_client(app_handle, pipe_handle, extra_env={"WEB_EXTENDED_API_ENABLED": "true"})
        emp = {"Cookie": f"{SESSION_COOKIE}=employee", "Origin": ORIGIN}
        des = {"Cookie": f"{SESSION_COOKIE}=designated", "Origin": ORIGIN}
        mgr = {"Cookie": f"{SESSION_COOKIE}=dept_manager", "Origin": ORIGIN}

        # 1. Employee with workflow_capabilities: compose enabled, filtered options, ALL_EMP, no PUBLIC, review banner
        emp_home = client.get("/ui", headers=emp)
        self.assertIn('href="https://testserver/ui/documents/new"', emp_home.text)
        self.assertNotIn("권한 제한", emp_home.text)
        emp_comp = client.get("/ui/documents/new", headers=emp)
        self.assertIn("검수 절차 안내", emp_comp.text)
        self.assertIn('value="ojt_guide"', emp_comp.text)
        self.assertIn('value="standard_template"', emp_comp.text)
        self.assertNotIn('value="official_policy"', emp_comp.text)
        self.assertIn('value="ALL_EMP"', emp_comp.text)
        self.assertNotIn('value="PUBLIC"', emp_comp.text)
        self.assertNotIn('value="HR"', emp_comp.text)

        # 2. benchmark_reference sends source_tier=2 and ALL/empty allowed_depts normalizes to ALL_EMP
        up = client.post("/ui/documents/upload", data={
            "submit_kind": "compose", "mode": "new", "title": "외부 참고 사례", "body": "참고 본문",
            "doc_type": "benchmark_reference", "dept_owner": "OPS", "allowed_depts": "ALL",
            "security_level": "C", "effective_from": "2026-12-10",
        }, headers={**HX, **mgr})
        self.assertEqual(up.status_code, 200)
        self.assertIn('name="source_tier"\r\n\r\n2', pipe_bodies[-1])
        self.assertIn('name="allowed_depts"\r\n\r\nALL_EMP', pipe_bodies[-1])

        # 3. can_approve=False disables approve with inclusive copy (both self-authored & reject-only reviewer)
        blocked_msg = "승인 권한 제한(본인 작성 문서 또는 반려 전용 검수자) · 관리자 승인 필요"
        mgr_dash = client.get("/ui/manager", headers=mgr)
        self.assertIn("승인 제한 · 관리자 승인 필요", mgr_dash.text)
        for hdrs in (mgr, {"Cookie": f"{SESSION_COOKIE}=designated_reject_only", "Origin": ORIGIN}):
            rev_page = client.get("/ui/admin/documents?view=review", headers=hdrs)
            self.assertEqual(rev_page.status_code, 200)
            self.assertIn(blocked_msg, rev_page.text)
            self.assertIn(f'disabled title="{blocked_msg}"', rev_page.text)
            self.assertIn("승인 불가 · 관리자 승인 필요", rev_page.text)
            self.assertNotIn("data-open-acl=", rev_page.text)
            self.assertNotIn("data-open-unpublish=", rev_page.text)

        # 4. Designated reviewer (employee + can_review=True): sidebar link + /ui/admin/documents open + approve 303
        des_home = client.get("/ui", headers=des)
        self.assertIn("문서 검수함", des_home.text)
        des_rev = client.get("/ui/admin/documents?view=all", headers=des)
        self.assertEqual(des_rev.status_code, 200)
        self.assertNotIn("전체 문서", des_rev.text)
        self.assertNotIn("data-open-acl=", des_rev.text)
        self.assertEqual(
            client.post(f"/ui/admin/documents/IT-OPS-701/versions/{vid}/approve", data={"reason": "검수 승인"},
                        headers=des, follow_redirects=False).status_code,
            303,
        )

    def test_settings_tolerates_missing_or_partial_sync_details(self):
        packs = {"active_pack": "it_service"}

        def app(request):
            if request.url.path == "/api/v1/ui/context":
                return httpx.Response(200, json={**CONTEXT, "authenticated": True})
            if request.url.path == "/api/v1/auth/me":
                return httpx.Response(200, json={"role": "admin", "dept_code": "OPS"})
            self.assertEqual(request.url.path, "/admin/v1/packs")
            return httpx.Response(200, json=packs)

        client = self.make_client(app)
        for fields, app_state, pipe_state in (
            ({}, "확인 필요", "확인 필요"),
            ({"status": "pending", "sync_details": None}, "확인 필요", "확인 필요"),
            ({"sync_details": {"app": "synced"}}, "반영 완료", "확인 필요"),
            ({"status": "pending", "sync_details": {"app": "synced", "pipe": "stale"}},
             "반영 완료", "최신 상태 아님"),
        ):
            with self.subTest(fields=fields), patch.dict(packs, fields):
                page = client.get("/ui/admin/settings", headers={"Cookie": f"{SESSION_COOKIE}=admin"})
                self.assertEqual(page.status_code, 200)
                self.assertIn("it_service", page.text)
                self.assertIn(f"<span>APP</span><strong>{app_state}</strong>", page.text)
                self.assertIn(f"<span>PIPE</span><strong>{pipe_state}</strong>", page.text)
                self.assertIn('status-dot is-warning">it_service</span>', page.text)

    def test_revision_requires_enabled_and_available_document_detail(self):
        details = []

        def app(request):
            if request.url.path == "/api/v1/ui/context":
                return httpx.Response(200, json={**CONTEXT, "authenticated": True})
            if request.url.path == "/api/v1/auth/me":
                return httpx.Response(200, json={"role": "dept_manager", "dept_code": "HR"})
            self.assertEqual(request.url.path, "/admin/v1/documents/IT-HR-001")
            details.append(request.url.path)
            return httpx.Response(404, json={"error": {"code": "NOT_FOUND", "message": "없음", "trace_id": "t"}})

        def pipe(request):
            self.fail("No PIPE call without verified document detail")

        headers = {"Origin": ORIGIN, "Cookie": f"{SESSION_COOKIE}=manager"}
        data = {"mode": "new_version", "doc_id": "IT-HR-001", "title": "개정", "body": "시험",
                "dept_owner": "HR", "security_level": "B", "allowed_depts": "HR,FIN"}
        for enabled, expected in (("", 503), ("true", 404)):
            with self.subTest(enabled=enabled):
                client = self.make_client(app, pipe, extra_env={"WEB_DOCUMENT_REVISION_ENABLED": enabled})
                page = client.get("/ui/documents/new?mode=new_version&doc_id=IT-HR-001", headers=headers)
                self.assertEqual(page.status_code, expected)
                self.assertNotIn('id="doc-body"', page.text)
                self.assertEqual(client.post("/ui/documents/upload", data=data, headers=headers).status_code, expected)
                self.assertEqual(len(details), 2 if enabled else 0)

    def _revision_case(self):
        calls = []
        detail = {"doc_id": "IT-HR-001", "security_level": "B", "dept_owner": "HR",
                  "allowed_depts": ["HR", "FIN"], "doc_type": "official_policy"}

        def app(request):
            if request.url.path == "/api/v1/ui/context":
                return httpx.Response(200, json={"authenticated": True, "account_dept": "HR",
                    "departments": {"HR": "인사", "FIN": "재무", "OPS": "지원"}})
            if request.url.path == "/api/v1/auth/me":
                return httpx.Response(200, json={"role": "dept_manager", "dept_code": "HR"})
            if request.url.path == "/admin/v1/documents/IT-HR-001":
                return httpx.Response(200, json=detail)
            self.fail(request.url.path)

        def pipe(request):
            if request.url.path == "/healthz":
                return httpx.Response(200, json={"status": "ok"})
            self.assertEqual(request.url.path, "/admin/v1/ingestion/uploads")
            calls.append(request.read())
            return httpx.Response(202, json={"job_id": "00000000-0000-0000-0000-000000000111"})

        client = self.make_client(app, pipe, extra_env={"WEB_DOCUMENT_REVISION_ENABLED": "true"})
        headers = {"Origin": ORIGIN, "Cookie": f"{SESSION_COOKIE}=manager"}
        form = {"title": "개정", "body": "합성", "dept_owner": "HR", "mode": "new_version",
                "security_level": "B", "doc_id": "IT-HR-001", "allowed_depts": "HR,FIN",
                "doc_type": "official_policy"}

        def upload(**changes):
            return client.post("/ui/documents/upload", data={**form, **changes},
                               headers=headers, follow_redirects=False).status_code

        return client, headers, detail, upload, calls

    def test_revision_locks_document_type_and_preserves_source_tier(self):
        client, headers, detail, upload, calls = self._revision_case()
        for doc_type, tier in (("official_policy", "1"), ("ojt_guide", "1"),
                               ("standard_template", "2"), ("benchmark_reference", "2")):
            with self.subTest(doc_type=doc_type), patch.dict(detail, doc_type=doc_type):
                page = client.get("/ui/documents/new?mode=new_version&doc_id=IT-HR-001", headers=headers)
                self.assertEqual(page.status_code, 200)
                select = re.search(r'<select[^>]*id="doc-type"[^>]*>(.*?)</select>', page.text, re.S)
                self.assertIsNotNone(select)
                self.assertEqual(select[1].count("<option"), 1)
                self.assertIn(f'value="{doc_type}" selected', select[1])
                self.assertEqual(upload(doc_type=doc_type), 303)
                for key, value in (("doc_type", doc_type), ("source_tier", tier)):
                    self.assertIn(f'name="{key}"\r\n\r\n{value}\r\n'.encode(), calls[-1])
        self.assertEqual(len(calls), 4)

    def test_revision_rejects_invalid_or_changed_types_before_pipe(self):
        client, headers, detail, upload, calls = self._revision_case()
        url = "/ui/documents/new?mode=new_version&doc_id=IT-HR-001"
        self.assertEqual(client.get(url, headers=headers).status_code, 200)
        for value in ("ojt_guide", "", ["ojt_guide", "official_policy"]):
            with self.subTest(value=value):
                self.assertEqual(upload(doc_type=value), 403)
        with patch.dict(detail, doc_type="ojt_guide"):
            self.assertEqual(upload(), 403)
            self.assertEqual(upload(doc_type=[]), 403)  # No field, even for the new-document default.
        for value in (None, "unknown", ["official_policy"]):
            with self.subTest(detail_type=value), patch.dict(detail, doc_type=value):
                self.assertEqual(client.get(url, headers=headers).status_code, 403)
                self.assertEqual(upload(doc_type="official_policy"), 403)
        self.assertEqual(calls, [])

    def test_revision_keeps_authoritative_multi_department_acl(self):
        client, headers, detail, upload, calls = self._revision_case()
        for acl in ("HR,FIN", [" FIN ", "HR"]):
            self.assertEqual(upload(allowed_depts=acl), 303)
            self.assertIn(b'name="allowed_depts"\r\n\r\nHR,FIN\r\n', calls[-1])
        page = client.get("/ui/documents/new?mode=new_version&doc_id=IT-HR-001", headers=headers)
        self.assertEqual(page.status_code, 200)
        self.assertIn('value="HR,FIN" selected', page.text)
        for changes in ({"mode": "new"}, {"dept_owner": "FIN"}, {"security_level": "A"},
                        {"security_level": "C", "allowed_depts": "ALL_EMP"},
                        *({"allowed_depts": acl} for acl in ("HR", "HR,OPS", "HR,FIN,PUBLIC",
                            "HR,FIN,FIN", "HR,,FIN", ["HR,FIN", "OPS"]))):
            with self.subTest(changes=changes):
                self.assertEqual(upload(**changes), 403)
        for changed in ({"allowed_depts": ["HR", "OPS"]}, {"allowed_depts": "HR,FIN"},
                        {"dept_owner": "FIN"}, {"doc_id": "IT-HR-002"}, {"security_level": None}):
            with self.subTest(changed=changed), patch.dict(detail, changed):
                self.assertEqual(upload(), 403)
        self.assertEqual(len(calls), 2)

    def test_missing_or_empty_capabilities_do_not_enable_document_actions(self):
        calls = []
        caps = {"can_upload": True, "can_review": True, "allowed_doc_types": ["ojt_guide"],
                "allowed_security_levels": ["C"], "allowed_modes": ["new"], "own_dept_only": True}
        cases = {
            "missing": {}, "null": {"workflow_capabilities": None},
            "empty": {"workflow_capabilities": {**caps, "allowed_doc_types": []}},
            "wrong_type": {"workflow_capabilities": {**caps, "can_upload": "true", "allowed_modes": "new"}},
            "limited": {"workflow_capabilities": caps},
        }

        def app(request):
            case = request.headers["cookie"].partition("=")[2]
            if request.url.path == "/api/v1/ui/context":
                return httpx.Response(200, json={**CONTEXT, "authenticated": True, **cases[case]})
            if request.url.path == "/api/v1/auth/me":
                return httpx.Response(200, json={"role": "admin", "dept_code": "OPS"})
            self.fail(f"Unexpected APP request: {request.url.path}")

        def pipe(request):
            calls.append(request.url.path)
            return httpx.Response(200, json={"status": "ok"})

        client = self.make_client(app, pipe, extra_env={"WEB_EXTENDED_API_ENABLED": "true"})
        form = {"title": "격리 문서", "body": "합성 본문", "dept_owner": "OPS", "allowed_depts": "ALL_EMP"}
        for case in ("missing", "null", "empty", "wrong_type"):
            headers = {"Origin": ORIGIN, "Cookie": f"{SESSION_COOKIE}={case}"}
            with self.subTest(case=case):
                page = client.get("/ui/documents/new", headers=headers)
                self.assertIn('class="btn btn-primary btn-lg" disabled', page.text)
                self.assertEqual(client.post("/ui/documents/upload", data=form, headers=headers).status_code, 403)
        headers = {"Origin": ORIGIN, "Cookie": f"{SESSION_COOKIE}=limited"}
        for changes in ({"doc_type": "official_policy"}, {"security_level": "D"},
                        {"mode": "new_version", "doc_id": "IT-OPS-001"}, {"dept_owner": "HR"},
                        {"allowed_depts": "PUBLIC"}):
            with self.subTest(changes=changes):
                result = client.post("/ui/documents/upload", data={**form, **changes}, headers=headers)
                self.assertEqual(result.status_code, 403)
        self.assertEqual(client.post("/ui/documents/upload", data={**form, "allowed_depts": ""}, headers=headers).status_code, 422)
        self.assertEqual(calls, [])

    def test_invalid_identifiers_or_unverified_pending_version_never_reach_review_write(self):
        pending_id = "00000000-0000-0000-0000-000000000111"
        other_id = "00000000-0000-0000-0000-000000000222"
        heads = {"missing": {}, "false": {"can_approve": False, "can_reject": False},
                 "wrong_type": {"can_approve": "true", "can_reject": "true"}}

        def app(request):
            tag = request.headers.get("cookie", "").partition("=")[2]
            if request.url.path == "/api/v1/ui/context":
                return httpx.Response(200, json={**CONTEXT, "authenticated": True})
            if request.url.path == "/api/v1/auth/me":
                return httpx.Response(200, json={"role": "admin"})
            if request.method == "GET" and request.url.path == "/admin/v1/documents/IT-OPS-001":
                return httpx.Response(200, json={"doc_id": "IT-OPS-001",
                    "pending": {"version_id": pending_id, **heads[tag]}})
            self.fail(f"Unexpected upstream request: {request.method} {request.url.path}")

        client = self.make_client(app)
        headers = {"Origin": ORIGIN, "Cookie": f"{SESSION_COOKIE}=missing"}
        for invalid in ("bad%21id", "space%20id"):
            self.assertEqual(client.get(f"/ui/documents/{invalid}", headers=headers).status_code, 422)
            self.assertEqual(client.post(f"/ui/admin/documents/{invalid}/versions/{pending_id}/approve",
                                         data={"reason": "test"}, headers=headers).status_code, 422)
        url = "/ui/admin/documents/IT-OPS-001/versions/"
        self.assertEqual(client.post(url + "wrong-id/approve", data={"reason": "test"}, headers=headers).status_code, 422)
        self.assertEqual(client.post(url + other_id + "/approve", data={"reason": "test"}, headers=headers).status_code, 409)
        for case in heads:
            for action in ("approve", "reject"):
                with self.subTest(case=case, action=action):
                    response = client.post(url + pending_id + "/" + action, data={"reason": "test"},
                                           headers={**headers, "Cookie": f"{SESSION_COOKIE}={case}"})
                    self.assertEqual(response.status_code, 403)
                    self.assertEqual(response.headers["Cache-Control"], "private, no-store")


if __name__ == "__main__":
    unittest.main()
