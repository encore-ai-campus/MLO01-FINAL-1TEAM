"""Opt-in browser entry and legacy bookmark regressions."""
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from uuid import UUID

import httpx
from fastapi.testclient import TestClient

from ui.api_client import SESSION_COOKIE
from ui import account_gateway
from ui.main import UI_ROOT, create_app, document_return_url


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

    def test_directory_requires_staff_and_selects_the_real_workspace(self):
        account_gateway.install(self.client.app)
        roles = {
            "admin": ("/admin/users", "/admin/approvals"),
            "dept_manager": ("/manager/members", "/manager/accounts", "/manager/accounts/new"),
        }
        installed = (UI_ROOT / "templates/_people_center.html").is_file()
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "templates").mkdir()
            with patch("ui.main.UI_ROOT", root), patch.dict(USER, role="admin"):
                self.assertEqual(self.client.get("/admin/users", headers=self.session).status_code, 404)
            (root / "templates/_people_center.html").touch()
            for role, urls in roles.items():
                for url in urls:
                    for other in {"admin", "dept_manager", "employee", "new_hire"} - {role}:
                        with patch.dict(USER, role=other):
                            self.assertEqual(self.client.get(url, headers=self.session).status_code, 403, url)
                    with patch.dict(USER, role=role), patch("ui.main.UI_ROOT", UI_ROOT if installed else root):
                        r = self.client.get(url, headers=self.session)
                        self.assertEqual((r.status_code, r.headers.get("location")),
                                         (303, "/home?workspace=accounts"), url)
                        if installed:
                            page = self.client.get(r.headers["location"], headers=self.session)
                            self.assertEqual(page.status_code, 200)
                            self.assertIn('id="people-center"', page.text, url)

    def test_pack_and_return_policy(self):
        for url in ("/ui/admin/settings/pack", "/admin/settings/pack"):
            self.assertEqual(self.client.get(url).status_code, 401)
            form = self.client.post(url, data={"reason": "test"})
            self.assertEqual((form.status_code, form.headers.get("location")), (303, "/login"))
            self.assertEqual(self.client.post(url, json={}).status_code, 401)
        for url in ("/admin/documents", "/manager/documents"):
            self.assertEqual(document_return_url(url, "/ui"), "/ui")
            self.assertEqual(document_return_url(url, "/ui", standard=True), url)
            self.assertEqual(document_return_url(url + "/other", "/ui", standard=True), "/ui")

    def test_handoff_accepts_both_document_paths_and_nothing_external(self):
        # Exercise the same URL parsers that serialize and restore each source link.
        js = (UI_ROOT / "static/js/ui.js").read_text(encoding="utf-8")
        functions = []
        for name in ("isSafeMdUrl", "handoffDocumentUrl"):
            start = js.index("function " + name + "(")
            functions.append(js[start:js.index("\n}", start) + 2])
        subprocess.run(["node", "-e", "\n".join(functions) + """
const assert = require("node:assert/strict");
const location = {origin:"https://web.test"};
for (const base of ["/ui/documents/", "/documents/"]) {
  const links = ["FIN-1", "HR_2"].map(id => base + id + "?doc_version=2&chunk_id=4");
  assert.deepEqual(links.map(v => handoffDocumentUrl(v + "&ignored=1")).map(handoffDocumentUrl), links);
  for (const value of ["https://other.test"+base+"A", "//other.test"+base+"A", base+"../bad",
                       base+"A/versions", base+"A%2FB"]) assert.equal(handoffDocumentUrl(value), null);
}
"""], check=True, timeout=15)

    def test_flag_and_guest_modes(self):
        compose = Path(__file__).parents[1] / "compose.yml"
        self.assertIn("WEB_CANONICAL_PATHS: ${WEB_CANONICAL_PATHS:-false}", compose.read_text(encoding="utf-8"))
        for flag in ("false", "1", "TRUE"):
            with patch.dict(os.environ, WEB_CANONICAL_PATHS=flag):
                self.assertNotIn("/home", {r.path for r in create_app(public_origin=ORIGIN).routes})
        for url in ("/ui/guest", "/ui/feedback", "/ui/portal"):
            self.assertEqual(self.client.get(url).headers["location"], url[3:])
        for url in ("/guest", "/erp", "/portal"):
            self.assertEqual(self.client.get(url).headers["location"], "/login")
        with patch.dict(os.environ, WEB_CANONICAL_PATHS="true", WEB_LOCAL_LOGIN_ENABLED="true",
                        WEB_LOGIN_REQUIRED="false"):
            app = create_app(public_origin="https://portal.test", api_origin="https://app.test",
                             transport=httpx.MockTransport(self.backend))
            with TestClient(app, base_url="https://portal.test", follow_redirects=False) as client:
                for url in ("/profile", "/chat", "/documents"):
                    self.assertEqual(client.get(url).headers.get("location"), "/login")
