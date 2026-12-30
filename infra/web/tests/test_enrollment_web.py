"""The setup consumer is only wired on the opt-in LOCAL host."""
import os
from unittest import TestCase
from unittest.mock import patch

from fastapi.testclient import TestClient

from ui.enrollment_entry import create_reviewed_web

ORIGIN = "https://review.invalid"


class ReviewedWeb(TestCase):
    def test_reviewed_web_includes_consumer_but_not_an_issuer(self):
        with patch.dict(os.environ, {"WEB_LOCAL_LOGIN_ENABLED": "true", "WEB_LOGIN_REQUIRED": "true",
                                     "WEB_PUBLIC_ORIGIN": ORIGIN}):
            web = create_reviewed_web(api_origin="https://app.invalid", public_origin=ORIGIN)
            with TestClient(web, base_url=ORIGIN) as client:
                for path in ("/password-setup", "/ui/static/js/password-setup.js",
                             "/ui/static/css/password-setup.css"):
                    response = client.get(path)
                    self.assertEqual(response.status_code, 200)
                self.assertEqual(client.get("/password-setup?unexpected=1").status_code, 404)
                self.assertEqual(client.post("/password-setup/complete", json={}).status_code, 403)
                self.assertNotIn("/api/v1/auth/applications", {r.path for r in web.web.routes})
        with patch.dict(os.environ, {"WEB_LOCAL_LOGIN_ENABLED": "false"}):
            with self.assertRaises(RuntimeError):
                create_reviewed_web(api_origin="https://app.invalid", public_origin=ORIGIN)
