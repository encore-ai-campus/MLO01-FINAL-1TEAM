"""Direct staff registration must not also authorize privileged operations."""
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from rag_api.auth import managed_accounts as accounts
from rag_api.auth.enrollment_entry import check_source
from rag_api.auth.reviewed_enrollment import EnrollmentBlocked
from rag_shared.errors import ApiError


class PrivilegedEnrollment(IsolatedAsyncioTestCase):
    async def test_department_head_requires_one_live_review(self):
        conn = AsyncMock()
        for grants in ([], [{"approval": uuid4()}, {"approval": uuid4()}]):
            with self.subTest(count=len(grants)), patch.object(accounts, "issue") as issue:
                conn.fetch.return_value = grants
                with self.assertRaises(EnrollmentBlocked):
                    await accounts.provision(conn, object(), object(),
                                             {"user_id": uuid4()}, recipient=uuid4())
                issue.assert_not_called()

    async def test_department_head_approval_is_bound_to_actor_target_and_reviewer(self):
        actor, target, reviewer, approval = (uuid4() for _ in range(4))
        conn = AsyncMock()
        conn.fetch.return_value = [{"approval": approval}]

        async def issue(db, controls, ref, *, authorize):
            self.assertIs(db, conn)
            self.assertEqual(ref, approval)
            grant = dict(requester=actor, reviewer=reviewer, approval=ref)
            profile = dict(recipient=target, role="dept_manager", manager=actor)

            async def check(person, evidence):
                await authorize(db, SimpleNamespace(**person), evidence,
                                SimpleNamespace(application_id=None))

            for field, value in (("recipient", actor), ("recipient", uuid4()),
                                 ("manager", uuid4()), ("role", "admin"),
                                 ("role", "company_admin"), ("role", "employee")):
                with self.subTest(field=field), self.assertRaises(EnrollmentBlocked):
                    await check({**profile, field: value}, grant)
            for invalid in (dict(reviewer=actor), dict(requester=reviewer)):
                with self.assertRaises(EnrollmentBlocked):
                    await check(profile, {**grant, **invalid})
            await check(profile, grant)

        request = object()
        with (patch.object(accounts, "pin") as pin, patch.object(accounts, "_audit") as audit,
              patch.object(accounts, "issue", side_effect=issue) as reserve):
            actor_row = {"user_id": actor, "role": "admin"}
            await accounts.provision(conn, object(), request, actor_row, recipient=target)
            reserve.assert_awaited_once()
            pin.assert_awaited_with(conn, request, actor_row)
            audit.assert_awaited_once_with(conn, None, approval, "head_authorized", actor)

    async def test_department_manager_cannot_designate_another_head(self):
        for role in ("employee", "new_hire", "dept_manager"):
            with (self.subTest(role=role), patch.object(accounts, "provision") as provision,
                  patch.object(accounts, "fields", return_value={"password": object(), "recipient": uuid4()}),
                  patch.object(accounts, "reconfirm")):
                with self.assertRaises(ApiError) as error:
                    await accounts.operate(AsyncMock(), object(), {"role": role},
                                           SimpleNamespace(method="POST"), "accounts/department-head")
                self.assertEqual(error.exception.http_status, 403)
                provision.assert_not_called()

    async def test_isolated_adapter_cannot_bind_to_an_application_database(self):
        conn = AsyncMock()
        controls = SimpleNamespace(isolated=True, authorized=AsyncMock(return_value=True))
        fixture = "local_init_lab_" + uuid4().hex
        for host, name in (("db.invalid", fixture), ("127.0.0.1", "application")):
            conn.fetchrow.return_value = dict(db=name, installed=True, cluster="local-init-disposable")
            with self.subTest(host=host), self.assertRaises(RuntimeError):
                await check_source(conn, controls, f"postgresql://{host}/{name}")
        controls.authorized.assert_not_called()
