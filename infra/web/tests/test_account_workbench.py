"""PC navigation is derived from the verified account, not from a query parameter."""
import os
from unittest import TestCase
from unittest.mock import patch
from uuid import UUID

import httpx
from fastapi.testclient import TestClient

from ui.api_client import SESSION_COOKIE
from ui.main import create_app


class AccountWorkbenchTests(TestCase):
    def setUp(self):
        self.user = dict(role="admin", name="Fixture", dept_code="FIN", user_id=str(UUID(int=1)),
                         account_management_available=True, account_writes_enabled=True)
        self.departments = {"FIN": "Finance"}
        self.waiting = [dict(name="Applicant", login_id="applicant", requested_dept_code="HR",
                             user_id=str(UUID(int=2)))]
        with patch.dict(os.environ, WEB_LOCAL_LOGIN_ENABLED="true", WEB_LOGIN_REQUIRED="true"):
            app = create_app(api_origin="https://app.test", public_origin="https://testserver",
                             transport=httpx.MockTransport(self.upstream))
        self.client = self.enterContext(TestClient(app, base_url="https://testserver",
                                                  client=("198.51.100.41", 50000)))
        self.client.headers["cookie"] = SESSION_COOKIE + "=sample"

    def upstream(self, request):
        self.assertEqual(request.method, "GET")
        return httpx.Response(200, json={
            "/api/v1/auth/me": self.user,
            "/api/v1/ui/context": dict(authenticated=True, account_user_id=self.user["user_id"],
                                        account_role=self.user["role"], account_dept="FIN",
                                        departments=self.departments),
            "/api/v1/auth/applications": dict(applications=self.waiting),
            "/api/v1/ojt/questions": {"questions": []},
        }[request.url.path])

    def test_home_follows_role_and_availability(self):
        for role, target in (("admin", "admin"), ("dept_manager", "team"),
                             ("employee", None), ("new_hire", None)):
            self.user["role"] = role
            for available in (True, False):
                with self.subTest(role=role, available=available):
                    self.user["account_management_available"] = available
                    page = self.client.get("/ui/groupware?role=admin")
                    self.assertEqual(page.status_code, 200)
                    self.assertNotIn("임베드 스니펫", page.text)
                    self.assertNotIn('class="nav-count"', page.text)
                    for route in ("admin", "team"):
                        self.assertEqual("/account-registration/" + route in page.text,
                                         available and target == route)

    def test_missing_department_and_empty_list(self):
        self.departments.clear()
        html = self.client.get("/account-registration/admin").text
        self.assertIn("배정 가능한 부서가 없습니다", html)
        self.assertIn('type="submit" disabled', html)
        self.waiting.clear()
        html = self.client.get("/account-registration/admin").text
        self.assertIn("현재 승인 대기 중인 계정 신청이 없습니다", html)
        self.assertNotIn('data-account-action="승인"', html)

    def test_approval_has_no_default_role_or_unrelated_department(self):
        html = self.client.get("/account-registration/admin").text
        self.assertIn('<option value="">역할 선택</option>', html)
        self.assertIn('<option value="">부서 선택</option>', html)
        self.assertNotIn('value="FIN" selected', html)
        self.assertNotIn('value="admin"', html)
        self.assertNotIn('value="dept_manager"', html)

    def test_no_first_setup_or_success_from_query(self):
        self.user["role"] = "dept_manager"
        self.user["account_writes_enabled"] = False
        html = self.client.get("/account-registration/team?result=approved").text
        self.assertIn('type="submit" disabled', html)
        self.assertNotIn("/account-registration/password-setup", html)
        self.assertNotIn("승인이 완료", html)
