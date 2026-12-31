"""No database, directory, secrets or deployment adapter required."""
from datetime import datetime, timezone
import json
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock
from uuid import uuid4

from ad_worker.login_id import candidates
from rag_api.auth.hires import Site, available, body, manager
from rag_api.auth.hire_dispatch import dispatch_ad
from rag_api.auth.managed_accounts import listing
from rag_api.auth.reviewed_enrollment import EnrollmentBlocked
from rag_api.knowledge_engine.acl import visible_set
from rag_shared.auth_context import AuthContext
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
        self.site = Site("Example", candidates, frozenset({"fixturelo01"}))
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
        db.fetch.return_value = [{"login": "fixturelo02"}]
        self.assertEqual(await available(db, self.site, self.payload), "fixturelo03")
        db.fetch.return_value = [{"login": name} for name in candidates("Fixture", "Lab-Only")]
        with self.assertRaises(ApiError):
            await available(db, self.site, self.payload)

    async def test_missing_ambiguous_and_cyclic_head(self):
        uid = uuid4()
        actor = dict(role="dept_manager", dept_code="FIN", user_id=uid)
        ctl = SimpleNamespace(company=uuid4())
        db = AsyncMock()
        db.fetchrow.return_value = dict(manager=uid, department="FIN", role="dept_manager")
        for heads in ([], [uid, uid], [uuid4()], [uid]):
            db.fetch.return_value = [dict(user_id=i) for i in heads]
            with self.assertRaises(ApiError):
                await manager(db, ctl, self.site, actor)

    async def test_local_does_not_dispatch(self):
        with self.assertRaises(EnrollmentBlocked):
            await dispatch_ad(None, None, self.site, uuid4(), 1, None)

    def test_system_administration_confers_no_department(self):
        ctx = AuthContext(principal_type="user", role="ADMIN", status="ACTIVE", dept_code="HR",
                          active_pack="base", snapshot_at=datetime.now(timezone.utc), system_admin=True)
        self.assertEqual(visible_set(ctx), ["PUBLIC", "ALL_EMP"])
        self.assertEqual(visible_set(ctx.model_copy(update={"extra_depts": ["FIN"]})),
                         ["PUBLIC", "ALL_EMP", "FIN"])

    async def test_technical_directory_does_not_expose_personnel_columns(self):
        actor = dict(user_id=uuid4(), role="admin", dept_code="HR")
        uid = uuid4()
        c = AsyncMock()
        c.fetch.return_value = [dict(user_id=uid, position="private", employee_no="private")]
        ctl = SimpleNamespace(company=uuid4())
        self.assertEqual(await listing(c, ctl, actor, "accounts", ""), {"accounts": [{"user_id": uid}]})
        self.assertEqual(await listing(c, ctl, actor, f"accounts/{uid}", ""), {"user_id": uid})
