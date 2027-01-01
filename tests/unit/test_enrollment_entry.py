"""Only opt-in hosts may expose the reviewed LOCAL service."""
import os
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from pydantic import ValidationError

from rag_api.auth.account_policy import ACCOUNT_POLICY, AccountPolicy
from rag_api.auth.enrollment_entry import check_source, create_reviewed_app
from rag_api.auth.managed_accounts import READ, WRITE, listing
from rag_shared.errors import ApiError
from ui import account_gateway


class Composition(IsolatedAsyncioTestCase):
    def test_account_policy_ceiling(self):
        self.assertEqual(ACCOUNT_POLICY.administration, ("admin",))
        self.assertEqual(ACCOUNT_POLICY.submission, ("dept_manager",))
        self.assertEqual(set(ACCOUNT_POLICY.staff_targets), {"employee", "new_hire"})
        for field, role in (("administration", "dept_manager"), ("submission", "employee"),
                            ("staff_targets", "admin"), ("administration", "new_hire")):
            with self.assertRaises(ValidationError):
                AccountPolicy(**{field: [role]})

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

    async def test_only_admin_can_read_directory_even_for_same_department(self):
        c = AsyncMock()
        uid = uuid4()
        manager = {"user_id": uuid4(), "role": "dept_manager", "dept_code": "FIN"}
        controls = SimpleNamespace(company=uuid4())
        c.fetch.return_value = [{"user_id": uid, "dept_code": "FIN"}]
        for path, query in (("accounts", ""), ("accounts", "example"), (f"accounts/{uid}", "")):
            with self.assertRaises(ApiError) as denied:
                await listing(c, controls, manager, path, query)
            self.assertEqual(denied.exception.http_status, 403)
        c.fetch.assert_not_called()
        admin = {**manager, "role": "admin"}
        self.assertEqual((await listing(c, controls, admin, "accounts", "example"))["accounts"][0]["user_id"], uid)
        self.assertEqual((await listing(c, controls, admin, f"accounts/{uid}", ""))["user_id"], uid)
        c.fetch.return_value = []
        for path in ("accounts/candidates", "applications"):
            self.assertTrue(await listing(c, controls, manager, path, ""))

    def test_paths_are_explicit_and_private(self):
        self.assertEqual(READ.pattern, account_gateway.READ.pattern)
        self.assertEqual(WRITE.pattern, account_gateway.WRITE.pattern)
        for path in ("applications/password-setup/complete", "accounts/issue", "applications/status",
                     "accounts/../me", "accounts/me/password/", "accounts/bootstrap"):
            self.assertIsNone(READ.fullmatch(path))
            self.assertIsNone(WRITE.fullmatch(path))
        self.assertTrue(WRITE.fullmatch(f"applications/{uuid4()}/approve"))
        self.assertFalse(READ.fullmatch("accounts/me/password"))
