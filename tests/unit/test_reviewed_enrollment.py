"""Fail-closed checks for the unmounted LOCAL enrollment candidate."""
from dataclasses import replace
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock
from uuid import uuid4

from fastapi import FastAPI
import httpx

from rag_api.auth.enrollment_routes import PREFIX, consumer
from rag_api.auth.first_admin_gate import EnrollmentBlocked
from rag_api.auth.reviewed_enrollment import consume, issue, Review, review_digest
from rag_shared.errors import ApiError
from test_first_admin_gate import Source


class Candidate(IsolatedAsyncioTestCase):
    def test_binding_cannot_be_transplanted(self):
        source = Source()
        b = source.binding
        review = Review(b, b, b.recipient, "DEPLOYED", uuid4(), None, source.now, None, "HR")
        for field in ("requester", "predecessor", "department_owner", "identified_recipient", "application_id"):
            with self.subTest(field=field):
                self.assertNotEqual(review_digest(review), review_digest(replace(review, **{field: uuid4()})))
        changed = replace(b, identity_policy=uuid4())
        self.assertNotEqual(review_digest(review), review_digest(replace(review, approved=changed, observed=changed)))

    async def test_no_caller_transaction(self):
        conn = SimpleNamespace(is_in_transaction=lambda: True)
        with self.assertRaises(EnrollmentBlocked):
            await issue(conn, None, uuid4())
        with self.assertRaises(EnrollmentBlocked):
            await consume(conn, None, "")

    async def test_no_public_issue_no_actor_override(self):
        app = FastAPI()
        app.state.login_origin = "https://local.invalid"
        app.state.login_service = object()
        pool = AsyncMock()
        app.include_router(consumer(pool, object()))

        @app.exception_handler(ApiError)
        async def handler(request, exc):
            from fastapi.responses import Response
            return Response(status_code=exc.http_status)

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=app.state.login_origin) as client:
            for action in ("issue", "reissue", "reserve", "revoke"):
                self.assertEqual((await client.post(PREFIX + "/" + action)).status_code, 404)
            path = PREFIX + "/complete"
            self.assertEqual((await client.post(path, json={})).status_code, 403)
            client.headers["Origin"] = app.state.login_origin
            self.assertEqual((await client.post(path + "?token=x", json={})).status_code, 403)
            for data in ({"role": "admin"}, {"token": None}, {"token": "x", "password": "x"}):
                res = await client.post(path, json=data)
                self.assertEqual(res.json(), {"status": "invalid"})
                self.assertIn("no-store", res.headers["cache-control"])
                self.assertNotIn("set-cookie", res.headers)
            app.state.account_writes_enabled = True
            self.assertEqual((await client.post(path, json={})).status_code, 503)
            pool.acquire.assert_not_called()
