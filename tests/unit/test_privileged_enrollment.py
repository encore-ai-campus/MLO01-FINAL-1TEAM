"""Direct staff registration must not also authorize privileged operations."""
from importlib.util import find_spec
from pathlib import Path
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, call, patch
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
        request = SimpleNamespace(method="POST", app=SimpleNamespace(state=SimpleNamespace(direct_hires=True)))
        for role in ("employee", "new_hire", "dept_manager"):
            with (self.subTest(role=role), patch.object(accounts, "provision") as provision,
                  patch.object(accounts, "fields", return_value={"password": object(), "recipient": uuid4()}),
                  patch.object(accounts, "reconfirm")):
                with self.assertRaises(ApiError) as error:
                    await accounts.operate(AsyncMock(), object(), {"role": role},
                                           request, "accounts/department-head")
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

    async def test_registration_contract_matches_the_installed_feature(self):
        root = Path(accounts.__file__).resolve().parents[3]
        proposal = root / "infra/database/proposals/local-auth"
        components = (Path(accounts.__file__).with_name("hires.py"),
                      proposal / "direct-hire.sql", proposal / "direct-hire-inbox.sql")
        if not any(p.exists() for p in components):
            # The base branch may still have only the legacy service.
            self.assertIsNone(find_spec("rag_api.auth.hires"))
            self.assertIsNone(find_spec("rag_api.auth.hire_dispatch"))
            self.assertFalse(accounts.WRITE.fullmatch("hires"))
            return
        for component in components:
            self.assertTrue(component.is_file() and component.stat().st_size, component.name)

        from ad_worker.login_id import candidates
        from rag_api.auth import hires

        site = hires.Site("Fixture", candidates, frozenset())
        request = SimpleNamespace(method="POST", app=SimpleNamespace(state=SimpleNamespace(direct_hires=site)))
        for actor, path in (("dept_manager", "applications"), ("admin", f"applications/{uuid4()}/approve")):
            with self.subTest(actor=actor), self.assertRaises(ApiError) as error:
                await accounts.operate(AsyncMock(), object(), {"role": actor}, request, path)
            self.assertEqual(error.exception.http_status, 403)

        # Exercise the real registration orchestration, with a DB double for CI without PostgreSQL.
        actor = dict(user_id=uuid4(), dept_code="FIN", role="dept_manager")
        ctl = SimpleNamespace(company=uuid4())
        version = str(uuid4())
        for role in ("new_hire", "employee"):
            key = uuid4()
            data = dict(request_id=str(key), role=role, organization_version=version,
                        name="시험대상", last_name="Fixture", first_name="Sample",
                        hire_date="2030-01-02", employee_no=key.hex, position="직원", job_title="사원")
            db = SimpleNamespace(is_in_transaction=lambda: True, execute=AsyncMock(),
                                 fetchval=AsyncMock(return_value=False), fetchrow=AsyncMock(return_value=None),
                                 fetch=AsyncMock(return_value=[]))
            with (self.subTest(role=role), patch.object(hires, "manager", return_value={"organization_version": version}),
                  patch.object(hires, "_audit") as audit, patch.object(hires, "notify") as notify):
                self.assertEqual(await hires.register(db, ctl, site, actor, data), key)
                writes = [" ".join(c.args[0].lower().split()) for c in db.execute.await_args_list]
                for table in ("upmutok_accounts.current_personnel", "public.user_account", "upmutok_accounts.hire"):
                    self.assertEqual(sum(s.partition("(")[0].strip() == f"insert into {table}"
                                         for s in writes), 1, table)
                self.assertFalse(any("approved_enrollment" in s or "upmutok_accounts.application" in s
                                     for s in writes))
                audit.assert_awaited_once()
                self.assertEqual(notify.await_args_list, [call(db, key, "registered"), call(db, key, "created")])
