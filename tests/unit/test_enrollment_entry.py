"""Only opt-in hosts may expose the reviewed LOCAL service."""
import os
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from fastapi.testclient import TestClient

from rag_api.auth.enrollment_entry import check_source, create_reviewed_app
from rag_api.auth.managed_accounts import READ, WRITE
from ui import account_gateway
from ui.enrollment_entry import create_reviewed_web

ORIGIN = "https://review.invalid"


class Composition(IsolatedAsyncioTestCase):
    async def test_boot_requires_all_adapters(self):
        with patch.dict(os.environ, {"AUTH_MODE": "local", "AUTH_REQUIRED": "true"}, clear=True):
            with self.assertRaises(RuntimeError):
                create_reviewed_app(object(), object())
            with self.assertRaises(RuntimeError):
                create_reviewed_app(None, None)

    async def test_missing_identity_or_release_is_not_authorization(self):
        conn = AsyncMock()
        controls = SimpleNamespace(isolated=True, authorized=AsyncMock(return_value=True))
        name = "local_init_lab_" + uuid4().hex
        url = "postgresql://127.0.0.1/" + name
        data = dict(db=name, installed=True, cluster="local-init-disposable", elevated="off",
                    account="rag_account_ops")
        for mismatch in (dict(cluster="different"), dict(installed=False), dict(db="different")):
            conn.fetchrow.return_value = {**data, **mismatch}
            with self.assertRaises(RuntimeError):
                await check_source(conn, controls, url)
        controls.authorized.assert_not_called()
        conn.fetchrow.return_value = data
        await check_source(conn, controls, url)
        controls.authorized.return_value = False
        with self.assertRaises(RuntimeError):
            await check_source(conn, controls, url)
        controls.isolated = False
        controls.authorized.return_value = True
        conn.fetchrow.return_value = {**data, "elevated": "on"}
        with self.assertRaises(RuntimeError):
            await check_source(conn, controls, url)

    def test_paths_are_explicit_and_private(self):
        self.assertEqual(READ.pattern, account_gateway.READ.pattern)
        self.assertEqual(WRITE.pattern, account_gateway.WRITE.pattern)
        for path in ("applications/password-setup/complete", "accounts/issue", "applications/status",
                     "accounts/../me", "accounts/me/password/", "accounts/bootstrap"):
            self.assertIsNone(READ.fullmatch(path))
            self.assertIsNone(WRITE.fullmatch(path))
        self.assertTrue(WRITE.fullmatch(f"applications/{uuid4()}/approve"))
        self.assertFalse(READ.fullmatch("accounts/me/password"))

    def test_reviewed_web_includes_consumer_but_not_an_issuer(self):
        with patch.dict(os.environ, {"WEB_LOCAL_LOGIN_ENABLED": "true", "WEB_LOGIN_REQUIRED": "true"}):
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
