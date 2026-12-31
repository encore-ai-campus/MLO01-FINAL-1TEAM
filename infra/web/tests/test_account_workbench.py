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
        self.app = app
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

    def mount_gateway(self):
        @self.app.get("/ui/account-api/{path:path}", name="ui-account-api")
        async def gateway(path: str):
            self.fail("The template must never prefetch account data")

    def test_no_gateway_no_controls_even_for_legacy_admin(self):
        page = self.client.get("/ui/groupware?workspace=accounts")
        self.assertEqual(page.status_code, 200)
        self.assertNotIn('id="people-entry"', page.text)
        self.assertNotIn('id="people-center"', page.text)
        self.assertNotIn('id="open-password-change"', page.text)

    def test_navigation_and_workspace_follow_session(self):
        self.mount_gateway()
        for role in ("admin", "dept_manager", "employee", "new_hire"):
            self.user["role"] = role
            self.user["account_management_available"] = False
            with self.subTest(role=role):
                manager = role in ("admin", "dept_manager")
                home = self.client.get("/ui/groupware?role=admin")
                self.assertEqual(home.status_code, 200)
                if role == "admin":
                    self.assertIn("Fixture · 시스템 관리자", home.text)
                self.assertIn('id="open-password-change"', home.text)
                self.assertNotIn("임베드 스니펫", home.text)
                self.assertNotIn('class="nav-count"', home.text)
                self.assertEqual('id="people-entry"' in home.text, manager)
                page = self.client.get("/ui/groupware?workspace=accounts&role=admin&result=approved")
                self.assertEqual(page.status_code, 200)
                self.assertEqual('id="people-center"' in page.text, manager)
                self.assertEqual('id="account-directory"' in page.text, role == "admin")
                self.assertEqual('id="operation-password"' in page.text, manager)
                self.assertNotIn("승인이 완료", page.text)
                self.assertNotIn('name="password"', page.text)
                self.assertNotIn('/api/v1/auth/applications', page.text)

    def test_directory_labels_do_not_grant_management_access(self):
        self.mount_gateway()
        for role in ("company_admin", "staff_extra"):
            self.user["role"] = role
            page = self.client.get("/ui/groupware?workspace=accounts&role=admin")
            self.assertEqual(page.status_code, 403)
            self.assertNotIn('id="people-center"', page.text)

    def test_legacy_pages_cannot_submit_or_render_provisioning_data(self):
        self.mount_gateway()
        for role, path in (("dept_manager", "team"), ("admin", "admin")):
            self.user["role"] = role
            for enabled in (False, True):
                self.user["account_writes_enabled"] = enabled
                html = self.client.get("/account-registration/" + path + "?result=approved").text
                self.assertEqual("workspace=accounts" in html, enabled)
                self.assertNotIn('action="/account-registration/', html)
                self.assertNotIn("/account-registration/password-setup", html)
                self.assertNotIn("Applicant", html)
                self.assertNotIn("승인이 완료", html)

    def test_direct_hire_requires_server_opt_in_and_gateway(self):
        self.app.state.direct_hire_enabled = True
        self.assertNotIn('id="onboarding"', self.client.get("/ui/groupware?workspace=accounts").text)
        self.mount_gateway()
        self.app.state.direct_hire_enabled = "false"
        page = self.client.get("/ui/groupware?workspace=accounts&direct_hire_enabled=true")
        self.assertNotIn('id="onboarding"', page.text)
        self.assertIn('id="account-directory"', page.text)

    def test_direct_hire_workspace_follows_verified_role(self):
        self.mount_gateway()
        self.app.state.direct_hire_enabled = True
        for role in ("employee", "new_hire", "dept_manager", "admin"):
            with self.subTest(role=role):
                self.user["role"] = role
                html = self.client.get("/ui/groupware?workspace=accounts&role=admin").text
                managed = role in ("dept_manager", "admin")
                self.assertEqual('id="onboarding"' in html, managed)
                self.assertEqual('id="hire-form"' in html, role == "dept_manager")
                self.assertNotIn("전사 문서 검수", html)
                self.assertNotIn("계정 신청", html)
                self.assertNotIn("인사 심사", html)
                self.assertNotIn('id="account-directory"', html)
                if managed:
                    self.assertIn('data-api="/ui/account-api"', html)
                    self.assertIn('data-actor="' + role + '"', html)
                    self.assertIn('data-subject="' + self.user["user_id"] + '"', html)
                    self.assertNotIn('name="dept_code"', html)
                    self.assertNotIn('name="manager_id"', html)
                    self.assertNotIn('name="login_id"', html)
                    self.assertIn('data-revoke="no"', html)

    def test_revoke_is_a_separate_server_capability(self):
        self.mount_gateway()
        self.app.state.direct_hire_enabled = True
        self.app.state.account_revoke_enabled = True
        for role in ("dept_manager", "admin"):
            self.user["role"] = role
            page = self.client.get("/ui/groupware?workspace=accounts")
            self.assertEqual('data-revoke="yes"' in page.text, role == "admin")
