"""No database, directory, secrets or deployment adapter required."""
import asyncio
from contextlib import nullcontext
from datetime import datetime, timezone
import json
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

from fastapi import FastAPI
import httpx

from ad_worker.login_id import candidates
from rag_api.auth import hires, hire_dispatch
from rag_api.auth.hires import Site, available, body, manager
from rag_api.auth.hire_dispatch import dispatch_ad
from rag_api.auth.managed_accounts import listing
from rag_api.auth.reviewed_enrollment import EnrollmentBlocked
from rag_api.knowledge_engine.acl import hidden_predicate
from rag_shared.auth_context import AuthContext, resolve_auth_context
from rag_shared.policy.document_view import Reader, can_view, reader, viewer
from rag_shared.policy_settings.document_view_permissions import DEFAULT_DOCUMENT_VIEW_PERMISSIONS, DocumentViewPermissions
from rag_shared.policy_settings.roles import DEFAULT_ROLES
from rag_shared.errors import ApiError


class Payload:
    headers = {"origin": "https://review.invalid", "content-type": "application/json"}
    app = SimpleNamespace(state=SimpleNamespace(login_origin=headers["origin"]))

    def __init__(self, data):
        self.data = data

    async def stream(self):
        yield json.dumps(self.data).encode()


class DirectHire(IsolatedAsyncioTestCase):
    def setUp(self):
        self.site = Site("Example", candidates, frozenset({"FixtureLO01"}))
        self.payload = dict(name="가상인", last_name="Fixture", first_name="Lab-Only",
                            employee_no="SYN-01", role="new_hire", hire_date="2030-01-03",
                            position="사원", job_title="팀원", request_id=str(uuid4()),
                            organization_version=str(uuid4()), password=str(uuid4()))

    async def test_server_fields_and_privileged_roles(self):
        for field in ("manager_id", "dept_code", "auth_provider", "company", "login_id", "status"):
            with self.subTest(field=field), self.assertRaises(ApiError):
                await body(Payload({**self.payload, field: "external"}), "hires")
        for role in ("admin", "company_admin", "dept_manager"):
            with self.subTest(role=role), self.assertRaises(ApiError):
                await body(Payload(dict(self.payload, role=role)), "hires")
        self.assertEqual(await body(Payload(self.payload), "hires"), self.payload)
        self.payload.pop("organization_version")
        with self.assertRaises(ApiError):
            await body(Payload(self.payload), "hires")

    async def test_reserved_and_previous_names(self):
        db = AsyncMock()
        db.fetch.return_value = [{"login": "FixtureLO02"}]
        self.assertEqual(await available(db, self.site, self.payload), "fixturelo03")
        db.fetch.return_value = [{"login": name} for name in candidates("Fixture", "Lab-Only")]
        with self.assertRaises(ApiError):
            await available(db, self.site, self.payload)

    async def test_missing_ambiguous_and_cyclic_head(self):
        uid = uuid4()
        actor = dict(role="dept_manager", dept_code="FIN", user_id=uid)
        ctl = SimpleNamespace(company=uuid4(), hr_department="HR")
        db = AsyncMock()
        db.fetchrow.return_value = dict(manager=uid, department="FIN", role="dept_manager")
        for heads in ([], [uid, uid], [uuid4()], [uid]):
            db.fetch.return_value = [dict(user_id=i) for i in heads]
            with self.assertRaises(ApiError):
                await manager(db, ctl, self.site, actor)

    async def test_hr_notifications_follow_the_locked_primary_head(self):
        db = AsyncMock()
        ctl = SimpleNamespace(company=uuid4(), hr_department="HR")
        actor = dict(user_id=uuid4(), role="dept_manager", dept_code="FIN")
        db.fetchrow.return_value = dict(manager=None, department="FIN", role="dept_manager",
                                        name="Lead", default_name="Finance")
        db.fetch.return_value = [dict(user_id=actor["user_id"], hr_head=False)]
        ctx = await hires.dispatch(db, ctl, self.site, actor, "hires/context", None)
        self.assertFalse(ctx["can_hr"])
        self.assertEqual(db.fetch.await_args.args[1:], ("FIN", "HR"))
        with self.assertRaises(ApiError):
            await hires.dispatch(db, ctl, self.site, actor, "notifications", None)
        db.fetchrow.return_value["department"] = "HR"
        with self.assertRaises(ApiError):
            await manager(db, ctl, self.site, actor)
        actor["dept_code"] = "HR"
        db.fetch.return_value = [dict(user_id=actor["user_id"], hr_head=True)]
        ctx = await hires.dispatch(db, ctl, self.site, actor, "hires/context", None)
        self.assertTrue(ctx["can_hr"])

    async def test_local_does_not_dispatch(self):
        with self.assertRaises(EnrollmentBlocked):
            await dispatch_ad(None, None, self.site, uuid4(), 1, None)

    async def test_system_administration_confers_no_department(self):
        ctx = AuthContext(principal_type="user", user_id=uuid4(), role="ADMIN", status="ACTIVE",
                          dept_code="HR", active_pack="base", snapshot_at=datetime.now(timezone.utc),
                          system_admin=True)
        request = SimpleNamespace(state=SimpleNamespace(active_pack="base"))
        who = reader(await resolve_auth_context(request, AsyncMock(return_value=ctx)),
                     DEFAULT_DOCUMENT_VIEW_PERMISSIONS, DEFAULT_ROLES)
        self.assertIsInstance(who, Reader)
        self.assertIsNone(hidden_predicate(who, ["base"], ctx.snapshot_at.date()))

        def doc(dept, level="B"):
            return dict(allowed_depts=[dept], security_level=level, doc_type="official_policy")

        self.assertTrue(can_view(who.view, doc("ALL_EMP", "C")))
        for dept in ("HR", "FIN"):
            for level in ("A", "B"):
                self.assertFalse(can_view(who.view, doc(dept, level)))
        invalid = ctx.model_copy(update={"extra_depts": ["FIN"]})
        with self.assertRaises(ApiError) as error:
            await resolve_auth_context(request, AsyncMock(return_value=invalid))
        self.assertEqual(error.exception.http_status, 503)

        policy = DocumentViewPermissions.model_validate({
            "rules": [{"who": {"roles": ["ADMIN"]}, "allowed_depts": ["FIN"]}],
            "hide_answers_citing_levels": [],
        })
        granted = viewer(ctx, policy, DEFAULT_ROLES)
        self.assertTrue(can_view(granted, doc("FIN")))
        self.assertFalse(can_view(granted, doc("HR")))
        self.assertFalse(can_view(granted, doc("FIN", "A")))
        chief = ctx.model_copy(update={"role": "COMPANY_ADMIN", "system_admin": False})
        self.assertTrue(can_view(viewer(chief, policy, DEFAULT_ROLES), doc("HR", "A")))

    async def test_technical_directory_does_not_expose_personnel_columns(self):
        actor = dict(user_id=uuid4(), role="admin", dept_code="HR")
        uid = uuid4()
        c = AsyncMock()
        c.fetch.return_value = [dict(user_id=uid, position="private", employee_no="private")]
        ctl = SimpleNamespace(company=uuid4())
        self.assertEqual(await listing(c, ctl, actor, "accounts", ""), {"accounts": [{"user_id": uid}]})
        self.assertEqual(await listing(c, ctl, actor, f"accounts/{uid}", ""), {"user_id": uid})

    async def test_withdrawal_during_lock_wait_never_dispatches(self):
        app = FastAPI()
        app.state.login_origin = Payload.headers["origin"]
        c = MagicMock()
        c.transaction.return_value = nullcontext()
        pool = SimpleNamespace(acquire=lambda: nullcontext(c))
        ctl = SimpleNamespace(hr_department="HR", authorized=AsyncMock(side_effect=[True, False]))
        hires.install(app, pool, ctl, self.site)
        waiting, resume = asyncio.Event(), asyncio.Event()

        async def wait_for_lock(*args):
            waiting.set()
            await resume.wait()

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url=app.state.login_origin, headers=Payload.headers) as client:
            with (patch.object(hires, "current_account", return_value={"role": "dept_manager"}),
                  patch.object(hires, "reconfirm"), patch.object(hires, "pin") as pin,
                  patch.object(hires, "lock_roster", side_effect=wait_for_lock),
                  patch.object(hires, "dispatch") as dispatch):
                task = asyncio.create_task(client.post("/api/v1/auth/hires", json=self.payload))
                await asyncio.wait_for(waiting.wait(), 3)
                pin.assert_awaited_once()
                self.assertEqual(ctl.authorized.await_count, 1)
                resume.set()
                with self.assertRaises(ApiError) as error:
                    await task
                self.assertEqual(error.exception.http_status, 403)
                pin.assert_awaited_once()
                self.assertEqual(ctl.authorized.await_count, 2)
                dispatch.assert_not_awaited()

    async def test_worker_wait_states_are_repollable_without_failure_events(self):
        key, uid, version = uuid4(), uuid4(), uuid4()
        c = MagicMock()
        c.is_in_transaction.return_value = False
        c.transaction.return_value = nullcontext()
        c.execute = AsyncMock()
        row = dict(user=uid, personnel_version=version, manager=uuid4(), department="FIN",
                   org_version="current", ad_result="queued")
        row["proposer"] = row["manager"]
        c.fetchrow = AsyncMock(return_value=row)
        ctl = SimpleNamespace(company=uuid4(), authorized=AsyncMock(return_value=True))
        site = Site("Example", candidates, frozenset(), "ad")
        job = f"{ctl.company}/{key}/1/join"
        adapter = AsyncMock()
        adapter.accept.return_value = SimpleNamespace(status=200, code="already_accepted", job=job)

        def outcome(state):
            return SimpleNamespace(status=state, job=job, user_id=uid, object_guid=uuid4(),
                                   personnel_version=version)

        with (patch.object(hire_dispatch, "manager", return_value={"organization_version": "current"}),
              patch.object(hire_dispatch, "_audit"), patch.object(hire_dispatch, "notify") as notify):
            for failure in (TimeoutError(), OSError(), SimpleNamespace(status=503)):
                adapter.accept.side_effect = [failure]
                self.assertEqual(await dispatch_ad(c, ctl, site, key, 1, adapter), "queued")
                adapter.accept.assert_awaited_with({"request_id": str(key), "revision": 1}, row)
                notify.assert_not_awaited()
                c.execute.assert_not_awaited()
            adapter.accept.side_effect = None
            row["ad_result"] = "accepted"
            adapter.inspect.side_effect = TimeoutError
            self.assertEqual(await dispatch_ad(c, ctl, site, key, 1, adapter), "accepted")
            notify.assert_not_awaited()
            adapter.inspect.side_effect = None
            adapter.inspect.reset_mock()
            for state in ("waiting_hire_date", "waiting_unlock", "busy", "retry_wait"):
                adapter.inspect.return_value = outcome(state)
                self.assertEqual(await dispatch_ad(c, ctl, site, key, 1, adapter), "accepted")
                row["ad_result"] = "accepted"
                notify.assert_not_awaited()
            adapter.inspect.return_value = outcome("manual_review")
            self.assertEqual(await dispatch_ad(c, ctl, site, key, 1, adapter), "failed")
            notify.assert_awaited_once_with(c, key, "failed")
            adapter.inspect.return_value = outcome("succeeded")
            self.assertEqual(await dispatch_ad(c, ctl, site, key, 1, adapter), "created")
            row["ad_result"] = "created"
            self.assertEqual(await dispatch_ad(c, ctl, site, key, 1, adapter), "created")
            notify.assert_awaited_with(c, key, "created")
            self.assertEqual(notify.await_count, 2)
            self.assertEqual(adapter.inspect.await_count, 6)
