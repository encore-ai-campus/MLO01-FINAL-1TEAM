"""Regression checks for the standalone WEB workspace templates."""
import os
import unittest
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from ui.main import create_app


class WorkspaceControls(unittest.TestCase):
    def setUp(self):
        self.message = None

        def handle(request):
            path = request.url.path
            if path == "/api/v1/ui/context":
                return httpx.Response(200, json={"departments": {}, "authenticated": True})
            if path == "/api/v1/auth/me":
                return httpx.Response(200, json={"name": "테스트", "role": "admin"})
            if path == "/api/v1/qa/answers":
                return httpx.Response(200, json={
                    "status": {"is_fallback": False}, "trace_id": "test",
                    "result": "no_evidence", "message": self.message,
                })
            return httpx.Response(404, json={"error": {"code": "NOT_FOUND", "message": "없음"}})

        with patch.dict(os.environ, WEB_LOCAL_LOGIN_ENABLED="true", WEB_LOGIN_REQUIRED="false"):
            app = create_app(api_origin="https://app.test", public_origin="https://testserver",
                             transport=httpx.MockTransport(handle))
        self.client = self.enterContext(TestClient(app, base_url="https://testserver"))

    def test_launcher_and_profile(self):
        desk = self.client.get("/ui")
        self.assertEqual(desk.status_code, 200)
        self.assertNotIn('id="gw-fab-btn"', desk.text)
        self.assertNotIn("IT 서비스 팩 · 운영 중", desk.text)
        self.assertNotIn("8시간 자동 만료", desk.text)
        self.assertIn("소속 정보 없음", desk.text)
        self.assertIn("비밀번호 초기화", desk.text)
        for path in ("/ui/groupware", "/ui/documents/new", "/ui/admin/settings"):
            with self.subTest(path=path):
                html = self.client.get(path).text
                self.assertEqual(html.count('id="gw-fab-btn"'), 1)
                self.assertEqual(html.count('id="gw-widget"'), 1)
                self.assertIn('aria-controls="gw-widget"', html)
                self.assertIn('aria-label="사내 규정 검색어"', html)
                self.assertIn('aria-label="AI에게 질문"', html)
                self.assertEqual(html.count('/css/workspace.css'), 1)
                if path != "/ui/groupware":
                    self.assertLess(html.index('class="sidebar-footer"'), html.index('id="gw-fab-btn"'))
                    self.assertLess(html.index('id="gw-fab-btn"'), html.index('</aside>'))
                    self.assertLess(html.index('</aside>'), html.index('id="gw-widget"'))
        self.assertEqual(self.client.get("/ui/static/css/workspace.css").status_code, 200)

    def test_profile_keyboard_controls_only_load_on_workspace_pages(self):
        for path in ("/ui", "/ui/admin/settings"):
            with self.subTest(path=path):
                html = self.client.get(path).text
                self.assertEqual(html.count("/js/workspace-controls.js"), 1)
                self.assertIn('id="user-card-btn"', html)
                self.assertIn('id="profile-modal"', html)
        self.assertNotIn("/js/workspace-controls.js", self.client.get("/login").text)
        script = self.client.get("/ui/static/js/workspace-controls.js")
        self.assertEqual(script.status_code, 200)
        self.assertIn("visibilitychange", script.text)
        self.assertIn("upmutok:session-change", script.text)

    def test_empty_message_has_a_next_step_and_api_message_wins(self):
        for self.message in (None, "", "근거 범위를 확인하세요."):
            response = self.client.post("/ui/qa", data={"question": "출장"},
                                        headers={"Origin": "https://testserver", "HX-Request": "true"})
            self.assertEqual(response.status_code, 200)
            self.assertIn('role="status"', response.text)
            self.assertIn(self.message or "질문을 구체화", response.text)
            self.assertNotIn(">None<", response.text)
