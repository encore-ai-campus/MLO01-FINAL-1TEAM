"""Opt-in browser entry and legacy bookmark regressions."""
import json
import os
from unittest import TestCase
from unittest.mock import patch
from uuid import UUID

import httpx
from fastapi.testclient import TestClient

from ui.api_client import SESSION_COOKIE
from ui.main import create_app


ORIGIN = "https://officemanlab.com"
USER = {"user_id": str(UUID(int=1)), "role": "employee", "name": "Fixture", "dept_code": "HR"}


class BrowserPathTests(TestCase):
    def setUp(self):
        self.sent = []
        with patch.dict(os.environ, WEB_CANONICAL_PATHS="true", WEB_LOCAL_LOGIN_ENABLED="true"):
            app = create_app(api_origin="https://app.test", public_origin=ORIGIN,
                             transport=httpx.MockTransport(self.backend))
        self.client = self.enterContext(TestClient(app, base_url=ORIGIN, follow_redirects=False,
                                                   client=("127.0.0.1", 1234)))
        self.session = {"Cookie": SESSION_COOKIE + "=synthetic", "Origin": ORIGIN}

    def backend(self, request):
        if request.url.path == "/api/v1/auth/me":
            if request.headers.get("cookie") == self.session["Cookie"]:
                return httpx.Response(200, json=USER)
            return httpx.Response(401, json={"error": {"code": "UNAUTHENTICATED",
                                                       "message": "login", "trace_id": "fixture"}})
        if request.url.path == "/api/v1/ui/context":
            return httpx.Response(200, json={"account_user_id": USER["user_id"], "departments": {},
                                            "account_role": USER["role"], "account_dept": "HR",
                                            "authenticated": True})
        self.sent.append((request.method, request.url.path, json.loads(request.content)))
        return httpx.Response(403, json={"error": {"code": "FORBIDDEN", "message": "closed", "trace_id": "t"}})

    def test_login_and_workspace(self):
        for url in ("/", "/login"):
            self.assertEqual(self.client.get(url).status_code, 200)
            self.assertEqual(self.client.get(url, headers=self.session).headers["location"], "/home")
        for url in ("/home", "/search", "/chat", "/documents", "/manager", "/admin", "/admin/approvals"):
            self.assertEqual(self.client.get(url).headers["location"], "/login", url)
        self.assertEqual(self.client.get("/home", headers=self.session).status_code, 200)
        for url in ("/admin", "/admin/users", "/admin/settings", "/manager", "/manager/accounts/new"):
            self.assertEqual(self.client.get(url, headers=self.session).status_code, 403, url)

    def test_old_bookmarks(self):
        r = self.client.get("/ui/groupware?workspace=accounts&doc_version=2&return_to=//invalid.test")
        self.assertEqual(r.headers["location"], "/home?workspace=accounts&doc_version=2")
        for tail in ("a%5Cb", "a%3Fb", "a%23b", "%252e%252e"):
            self.assertEqual(self.client.get("/ui/documents/" + tail).status_code, 404)
        for old, new in (("/ui", "/search"), ("/ui/qa", "/chat"), ("/ui/groupware", "/home"),
                         ("/ui/manager/docs", "/manager/documents"), ("/ui/admin/ojt", "/admin/questions"),
                         ("/account-registration/team", "/manager/accounts/new"),
                         ("/account-registration/admin", "/admin/approvals"),
                         ("/ui/documents/FIN-1", "/documents/FIN-1")):
            r = self.client.get(old + "?chunk_id=11&next=https://invalid.test&token=drop")
            self.assertEqual((r.status_code, r.headers["location"]), (308, new + "?chunk_id=11"))
        self.assertEqual(self.client.get("/ui/documents//invalid.test").status_code, 404)
        self.assertEqual(self.client.get("/ui/qa", headers={"HX-Request": "true"}).status_code, 401)

    def test_same_origin_posts_keep_method_body_and_errors(self):
        for url in ("/ui/qa", "/chat"):
            form = {"question": "기한", "doc_ids": ["HR-01", "HR-02"]}
            denied = self.client.post(url, headers={**self.session, "Origin": "https://invalid.test"}, data=form)
            self.assertEqual(denied.status_code, 403)
            n = len(self.sent)
            r = self.client.post(url, headers={**self.session, "HX-Request": "true"}, data=form)
            self.assertEqual(r.status_code, 403)
            self.assertNotIn("location", r.headers)
            self.assertEqual(self.sent[n:], [("POST", "/api/v1/qa/answers", form)])
        self.assertEqual(len(self.sent), 2)

    def test_profile_and_members_require_checked_sessions(self):
        for path in ("/profile", "/profile/security", "/password/change", "/manager/members"):
            self.assertEqual(self.client.get(path).headers["location"], "/login")
        self.assertEqual(self.client.get("/profile", headers=self.session).status_code, 200)
        self.assertEqual(self.client.get("/password/change", headers=self.session).status_code, 404)
        self.assertEqual(self.client.get("/manager/members", headers=self.session).status_code, 403)

    def test_machine_and_static_paths(self):
        for url in ("/api/v1/ui/context", "/admin/v1/documents", "/ui/demo", "/account-api/accounts"):
            self.assertEqual(self.client.get(url).status_code, 404)
        for url in ("/static/login/session.js", "/ui/static/login/session.js"):
            self.assertEqual(self.client.get(url).status_code, 200)
        self.assertEqual(self.client.get("/ui/documents/jobs/" + str(UUID(int=2))).status_code, 401)
