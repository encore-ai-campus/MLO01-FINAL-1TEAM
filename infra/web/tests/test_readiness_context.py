"""Readiness must reflect APP failures even when a probe follows redirects."""
import os
from unittest import TestCase
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from ui.api_client import SESSION_COOKIE
from ui.main import create_app


class ReadinessContext(TestCase):
    def test_context_failures_and_session_lookup(self):
        for local, signed_in, context, me, ready, home in [
            (False, False, 200, None, 200, 200),
            (False, False, 404, None, 404, 404),
            (True, False, 200, None, 200, 200),
            (True, False, 404, None, 404, 404),
            (True, False, 503, None, 503, 503),
            (True, False, "malformed", None, 502, 502),
            (True, False, "timeout", None, 504, 504),
            (True, False, 401, None, 401, 303),
            (True, True, 200, 200, 200, 200),
            (True, True, 200, 404, 404, 404),
            (True, True, 200, 401, 401, 303),
        ]:
            with self.subTest(local=local, signed_in=signed_in, context=context, me=me):
                seen = []

                def upstream(req):
                    path = req.url.path
                    seen.append(path)
                    if path == "/api/v1/ui/context":
                        status = context
                        if status == "timeout":
                            raise httpx.ReadTimeout("timeout", request=req)
                        if status == "malformed":
                            return httpx.Response(200, json={"departments": []})
                        if status == 200:
                            return httpx.Response(200, json={"departments": {}, "authenticated": signed_in})
                    else:
                        self.assertEqual(path, "/api/v1/auth/me")
                        self.assertEqual(req.headers["Cookie"], f"{SESSION_COOKIE}=fixture")
                        status = me
                        if status == 200:
                            return httpx.Response(200, json={"role": "admin", "name": "fixture"})
                    return httpx.Response(status, json={"error": {"code": "TEST", "message": "test", "trace_id": "t"}})

                with patch.dict(os.environ, WEB_LOCAL_LOGIN_ENABLED=str(local).lower()):
                    web = create_app(api_origin="https://app.test", public_origin="https://web.test",
                                     transport=httpx.MockTransport(upstream))
                expected = ["/api/v1/ui/context"] + (["/api/v1/auth/me"] if signed_in else [])
                with TestClient(web, base_url="https://web.test") as client:
                    if signed_in:
                        client.cookies.set(SESSION_COOKIE, "fixture")
                    self.assertEqual(client.get("/healthz").status_code, 200)
                    self.assertFalse(seen)
                    for path, code in [("/readyz", ready), ("/ui", home)]:
                        seen.clear()
                        result = client.get(path, follow_redirects=False)
                        self.assertEqual(result.status_code, code)
                        self.assertEqual(seen, expected)
                    self.assertEqual(client.get("/readyz", headers={"HX-Request": "true"}).status_code, ready)
                    response = client.get("/readyz")
                    self.assertEqual(response.status_code, ready)
                    self.assertEqual(response.history, [])
                    self.assertEqual(response.json(), {"status": "ok" if ready == 200 else "not_ready"})
                    if context == 404:
                        self.assertEqual(client.get("/ui/groupware").status_code, 200)
