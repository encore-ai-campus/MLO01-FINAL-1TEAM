"""WEB01's official HTTPS entry must never render a guest workspace."""
import os
from unittest import TestCase
from unittest.mock import patch
from uuid import UUID

import httpx
from fastapi.testclient import TestClient

from ui.api_client import SESSION_COOKIE
from ui.main import create_app


ORIGIN = "https://officemanlab.com"
ME = "/api/v1/auth/me"
CONTEXT = "/api/v1/ui/context"
HOME = "/ui/groupware"
ACCOUNT = dict(user_id=str(UUID(int=1)), name="검증 사용자", role="employee", dept_code="HR")
DENIED = {"error": {"code": "UNAUTHENTICATED", "message": "login", "trace_id": "test"}}
SESSION = {"Cookie": SESSION_COOKIE + "=synthetic"}


class Web01Session(TestCase):
    def setUp(self):
        self.calls = []
        self.observed = []
        self.account = ACCOUNT
        self.auth_failure = None
        self.context_failure = None
        self.client = self.site()

    def site(self, enabled=True, origin="https://app.test", pipe=None):
        with patch.dict(os.environ, {"WEB_LOCAL_LOGIN_ENABLED": str(enabled).lower(),
                                     "WEB_LOGIN_REQUIRED": "false", "APP_API_ORIGIN": "",
                                     "WEB_EXTENDED_API_ENABLED": "true"}):
            web = create_app(api_origin=origin, public_origin=ORIGIN, transport=httpx.MockTransport(self.api),
                             pipe_origin="https://pipe.test" if pipe else None,
                             pipe_transport=httpx.MockTransport(pipe) if pipe else None)
        return self.enterContext(TestClient(web, base_url=ORIGIN, follow_redirects=False, client=("127.0.0.1", 12001)))

    def api(self, req):
        self.calls.append(req.url.path)
        self.observed.append(req.headers.get("X-Upmutok-Session"))
        valid = req.headers.get("cookie") == SESSION["Cookie"]
        if req.url.path == ME:
            if isinstance(self.auth_failure, Exception):
                raise self.auth_failure
            if self.auth_failure is not None:
                return self.auth_failure
            return httpx.Response(200, json=self.account) if valid else httpx.Response(401, json=DENIED)
        if req.url.path == "/api/v1/documents/OPS-001":
            return self.document_failure
        if req.url.path.endswith("/ojt-questions"):
            return httpx.Response(503, json={"error": {"code": "OJTS_UNAVAILABLE", "message": "internal",
                                                       "trace_id": "app-failure-42"}})
        self.assertEqual(req.url.path, CONTEXT)
        if self.context_failure is not None:
            return self.context_failure
        return httpx.Response(200, json={
            "workflow_capabilities": getattr(self, "capabilities", None),
            "departments": {}, "authenticated": valid, "account_user_id": ACCOUNT["user_id"] if valid else None,
            "account_role": self.account["role"] if valid else None, "account_dept": "HR" if valid else None,
        })

    def closed(self, response, status):
        self.assertEqual(response.status_code, status)
        self.assertIn("no-store", response.headers["cache-control"])
        for marker in ("gw-shell", "gw-portal", "ui-logout", "전사 문서 검수", "embed-widget",
                       "session-account-id", "js/ui.js", "검증 사용자"):
            self.assertNotIn(marker, response.text)

    def test_first_visit_has_no_workspace_or_business_requests(self):
        for token in (None, "expired", "fake"):
            headers = {"Cookie": SESSION_COOKIE + "=" + token} if token else {}
            root = self.client.get("/", headers=headers)
            self.closed(root, 200)
            self.assertEqual(root.content, self.client.get("/login", headers=headers).content)
            self.assertIn('id="credentials"', root.text)
            for selector in ("signup-form", "auth-signup-panel", "공개 문서 포털", "ui/groupware?"):
                self.assertNotIn(selector, root.text)
        self.assertEqual(self.calls, [ME] * 6)
        self.assertEqual(self.client.get("/ui/static/login/login.js").status_code, 200)
        self.assertEqual(self.client.get("/healthz").status_code, 200)
        self.assertEqual(self.calls, [ME] * 6)

    def test_protected_document_denial_never_falls_back_to_the_guest_portal(self):
        for status, code, label in ((403, "FORBIDDEN", "열람 권한을 확인해 주세요"),
                                    (409, "REVIEW_VERSION_CHANGED", "검수 목록 다시 확인")):
            self.document_failure = httpx.Response(status, json={
                "error": {"code": code, "message": "검증용 오류", "trace_id": "fixture"}
            })
            path = "/ui/documents/OPS-001"
            full = self.client.get(path, headers=SESSION)
            self.closed(full, status)
            self.assertIn(label, full.text)
            self.assertIn("검증용 오류", full.text)
            for marker in ("가입 신청", "공개 문서 포털", "live-shell", "<form"):
                self.assertNotIn(marker, full.text)
            partial = self.client.get(path, headers={**SESSION, "HX-Request": "true"})
            self.assertEqual(partial.status_code, status)
            self.assertEqual(partial.headers["X-Upmutok-Fragment"], "true")
            self.assertNotIn("request-title", partial.text)

    def test_protected_aliases_and_requests(self):
        for path in (HOME, "/ui", "/ui/", "/ui/guest", "/ui/portal", "/erp", "/ui/admin/settings",
                     "/ui/manager", "/ui/guest/documents/test", "/account-registration/team"):
            result = self.client.get(path)
            self.closed(result, 303)
            self.assertEqual(result.headers["location"], "/login")
        for path in ("/ui/qa", "/ui/search", "/ui/guest/search", "/ui/admin/settings/pack"):
            self.closed(self.client.post(path, headers={"Origin": ORIGIN}), 401)
        for headers in ({"HX-Request": "true"}, {"Accept": "application/json"}):
            self.closed(self.client.get(HOME, headers=headers), 401)
        self.assertEqual(set(self.calls), {ME})
        self.assertEqual(len(self.client.get(HOME, follow_redirects=True).history), 1)

    def test_authenticated_entry_rechecks_session_and_permissions(self):
        for path in ("/", "/login?next=https://other.invalid"):
            result = self.client.get(path, headers=SESSION)
            self.assertEqual((result.status_code, result.headers["location"]), (303, HOME))
        self.assertEqual(self.calls, [ME, CONTEXT, ME, CONTEXT])
        self.client.cookies.set(SESSION_COOKIE, "synthetic")
        result = self.client.get("/", follow_redirects=True)
        self.assertEqual(len(result.history), 1)
        self.assertIn("검증 사용자", result.text)
        self.assertIn("no-store", result.headers["cache-control"])
        self.assertEqual(self.calls[-4:], [ME, CONTEXT, ME, CONTEXT])
        for path in ("/ui/admin/settings", "/ui/manager"):
            self.assertEqual(self.client.get(path).status_code, 403)
        self.assertEqual(self.client.post("/ui/qa", headers={"Origin": "https://wrong.invalid"}).status_code, 403)
        self.auth_failure = httpx.Response(401, json=DENIED)
        self.closed(self.client.get(HOME), 303)
        self.closed(self.client.get("/"), 200)

    def test_me_and_context_fail_closed(self):
        for failure in (httpx.ReadTimeout("fixture"), httpx.ConnectError("fixture"),
                        httpx.Response(404, json=DENIED), httpx.Response(503, json=DENIED),
                        httpx.Response(200, text="invalid"), httpx.Response(200, json=ACCOUNT | {"user_id": "bad"}),
                        httpx.Response(200, json=ACCOUNT | {"role": None}), httpx.Response(200, json=[]),
                        httpx.Response(401, json={})):
            self.auth_failure = failure
            for path in ("/", "/login", HOME):
                result = self.client.get(path, headers=SESSION)
                self.closed(result, 503)
                self.assertIn("다시 시도", result.text)
            self.assertGreaterEqual(self.client.get("/readyz").status_code, 400)
        self.assertEqual(set(self.calls), {ME})
        self.auth_failure = httpx.Response(200, json=ACCOUNT)
        self.closed(self.client.get("/"), 503)  # 200 without a cookie is inconsistent
        self.auth_failure = None
        for bad in (httpx.Response(200, json={"departments": {}, "authenticated": False}),
                    httpx.Response(401, json=DENIED), httpx.Response(404, json=DENIED),
                    httpx.Response(200, json={}), httpx.Response(503, json=DENIED)):
            self.context_failure = bad
            self.closed(self.client.get(HOME, headers=SESSION), 503)
            self.assertGreaterEqual(self.client.get("/readyz", headers=SESSION).status_code, 400)

    def test_mixed_principals_block_pages_and_writes_before_dispatch(self):
        valid = {"departments": {}, "authenticated": True, "account_user_id": ACCOUNT["user_id"],
                 "account_role": ACCOUNT["role"], "account_dept": ACCOUNT["dept_code"]}
        for key, value in (("account_user_id", str(UUID(int=2))), ("account_role", "admin"),
                           ("account_dept", "OPS"), ("authenticated", False)):
            for invalid in (valid | {key: value}, {k: v for k, v in valid.items() if k != key}):
                with self.subTest(key=key, missing=key not in invalid):
                    self.context_failure = httpx.Response(200, json=invalid)
                    for path in ("/", "/login", HOME, "/ui/manager", "/readyz"):
                        self.closed(self.client.get(path, headers=SESSION), 503)
                    self.closed(self.client.post("/ui/qa", headers=SESSION | {"Origin": ORIGIN}), 503)
        self.assertEqual(set(self.calls), {ME, CONTEXT})

    def test_disabled_or_unconfigured_is_unavailable(self):
        for client in (self.site(False), self.site(origin=None)):
            for path in ("/", "/login", HOME, "/ui/portal", "/readyz"):
                self.closed(client.get(path), 503)
        self.assertFalse(self.calls)
        self.assertEqual(self.client.get("/readyz").status_code, 200)

    def test_new_hire_is_not_a_manager(self):
        self.account = ACCOUNT | {"role": "new_hire"}
        self.assertEqual(self.client.get("/", headers=SESSION).status_code, 303)
        home = self.client.get(HOME, headers=SESSION)
        self.assertEqual(home.status_code, 200)
        self.assertIn('id="ui-logout"', home.text)
        self.assertNotIn("전사 문서 검수", home.text)
        for path in ("/ui/manager", "/ui/admin/settings"):
            self.closed(self.client.get(path, headers=SESSION), 403)
        self.account = ACCOUNT | {"role": "unsupported"}
        self.closed(self.client.get(HOME, headers=SESSION), 403)

    def test_form_expired_and_dependency_down(self):
        path = "/ui/manager/ojt-questions"
        fields = {"questions": "private draft"}
        headers = {"Origin": ORIGIN, "Accept": "text/html"}
        expired = self.client.post(path, headers=headers, data=fields)
        self.assertEqual((expired.status_code, expired.headers["location"]), (303, "/login"))
        self.account = ACCOUNT | {"role": "dept_manager"}
        outage = self.client.post(path, headers=headers | SESSION, data=fields)
        self.assertEqual(outage.status_code, 503)
        self.assertIn("text/html", outage.headers["content-type"])
        for expected in ("OJTS_UNAVAILABLE", "app-failure-42", "문의 번호"):
            self.assertIn(expected, outage.text)
        for hidden in ("SESSION_UNAVAILABLE", "private draft", "internal"):
            self.assertNotIn(hidden, outage.text)
        api = self.client.post(path, headers=headers | SESSION | {"Accept": "application/json"}, data=fields)
        self.assertEqual(api.json()["error"]["code"], "OJTS_UNAVAILABLE")
        self.assertEqual(api.json()["error"]["trace_id"], "app-failure-42")

    def test_readiness_rejects_missing_anonymous_keys(self):
        anonymous = dict(departments={}, authenticated=False, account_user_id=None, account_role=None, account_dept=None)
        for key in anonymous:
            self.context_failure = httpx.Response(200, json={k:v for k,v in anonymous.items() if k != key})
            self.assertEqual(self.client.get("/readyz").status_code, 503)
        self.context_failure = None
        self.assertEqual(self.client.get("/readyz").status_code, 200)
        self.assertEqual(self.observed[-2:], ["observe", "observe"])

    def test_job_status_cannot_extend_session(self):
        path = "/ui/documents/jobs/00000000-0000-4000-8000-000000000001"
        self.assertEqual(self.client.get(path, headers=SESSION).status_code, 403)
        self.assertEqual(self.observed, ["observe", "observe"])
        self.client.get(HOME, headers=SESSION)
        self.assertEqual(self.observed[-2:], [None, None])

    def test_authorized_job_poll_reaches_pipe_without_renewal(self):
        job_id = str(UUID(int=1))
        self.account = {**ACCOUNT, "role": "dept_manager"}
        self.capabilities = {"can_upload": True, "allowed_doc_types": ["official_policy"],
                             "allowed_security_levels": ["B"], "allowed_modes": ["new"]}
        requests = []

        def status(req):
            requests.append((req.method, req.url.path, req.headers.get("cookie") == SESSION["Cookie"]))
            return httpx.Response(200, json={"job_id": job_id, "status": "processing"})

        client = self.site(pipe=status)
        response = client.get(f"/ui/documents/jobs/{job_id}", headers=SESSION)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["job_id"], job_id)
        self.assertEqual(requests, [("GET", f"/admin/v1/ingestion/uploads/{job_id}", True)])
        self.assertEqual(self.calls, [ME, CONTEXT])
        self.assertEqual(self.observed, ["observe", "observe"])

    def test_acl_and_contact_information(self):
        self.document_failure = httpx.Response(403, json={"error": {
            "code": "ACL_DENIED", "message": "denied", "trace_id": "a123",
            "dept_name": "인사부", "text": "열람을 신청하세요."}})
        result = self.client.get("/ui/documents/OPS-001", headers=SESSION)
        self.closed(result, 403)
        for expected in ("소관 부서", "인사부", "열람을 신청하세요."):
            self.assertIn(expected, result.text)
