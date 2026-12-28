"""Synthetic WEB01 session. No real cookies, account creation or external requests."""

import os
from unittest import TestCase
from unittest.mock import patch
from uuid import UUID

from fastapi.testclient import TestClient
import httpx

from ui.api_client import SESSION_COOKIE
from ui.main import create_app


class NewHireSession(TestCase):
    def test_entry_role_consistency_and_expiry(self):
        account = dict(user_id=str(UUID(int=7)), name="Fixture", dept_code="HR", role="new_hire")
        context = dict(departments={}, authenticated=True, account_user_id=account["user_id"],
                       account_dept="HR", account_role="new_hire")
        expired = False

        def api(request):
            self.assertEqual(request.url.host, "app.test")
            self.assertEqual(request.headers.get("cookie"), SESSION_COOKIE + "=fixture")
            if request.url.path == "/api/v1/auth/me":
                if expired:
                    return httpx.Response(401, json={"error": {"code": "UNAUTHENTICATED",
                                                              "message": "expired", "trace_id": "test"}})
                return httpx.Response(200, json=account)
            self.assertEqual(request.url.path, "/api/v1/ui/context")
            return httpx.Response(200, json=context)

        origin = "https://web.test"
        with patch.dict(os.environ, WEB_LOCAL_LOGIN_ENABLED="true", WEB_LOGIN_REQUIRED="true",
                        WEB_EXTENDED_API_ENABLED="true", APP_API_ORIGIN=""):
            site = create_app(api_origin="https://app.test", public_origin=origin,
                              transport=httpx.MockTransport(api))
        with TestClient(site, base_url=origin, follow_redirects=False) as client:
            client.cookies.set(SESSION_COOKIE, "fixture")
            for path in ("/", "/login"):
                response = client.get(path)
                self.assertEqual(response.status_code, 303, path)
                self.assertEqual(response.headers["location"], "/ui/groupware")
            home = client.get("/ui/groupware")
            self.assertEqual(home.status_code, 200)
            self.assertIn("no-store", home.headers["cache-control"])
            self.assertEqual(client.get("/ui/admin/settings").status_code, 403)
            context["account_role"] = "admin"
            self.assertEqual(client.get("/ui/groupware").status_code, 503)
            context["account_role"] = "new_hire"
            expired = True
            self.assertEqual(client.get("/ui/groupware").status_code, 303)
