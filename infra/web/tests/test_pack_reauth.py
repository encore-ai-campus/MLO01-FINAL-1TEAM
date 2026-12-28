import json
import os
import re
import unittest
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient
from ui.api_client import SESSION_COOKIE
from ui.main import create_app

ORIGIN = "https://web.test"
PAGE = "/ui/admin/settings"
PACK = PAGE + "/pack"


class PackFormTests(unittest.TestCase):
    def test_only_confirmed_app_and_pipe_sync_is_green(self):
        def api(req):
            self.assertEqual(req.method, "GET")
            if req.url.path == "/api/v1/ui/context":
                return httpx.Response(200, json={"authenticated": True, "departments": {"HR": "인사"}})
            if req.url.path == "/api/v1/auth/me":
                return httpx.Response(200, json={"role": "admin", "name": "fixture"})
            self.assertEqual(req.url.path, "/admin/v1/packs")
            return httpx.Response(200, json={"active_pack": "it_service", "status": status,
                                             "available_packs": ["retail"], "sync_details": details})

        with patch.dict(os.environ, WEB_LOCAL_LOGIN_ENABLED="true"):
            app = create_app(api_origin="https://app.test", public_origin=ORIGIN, transport=httpx.MockTransport(api))
        with TestClient(app, base_url=ORIGIN, client=("198.51.100.15", 443)) as client:
            client.headers.update({"Cookie": f"{SESSION_COOKIE}=admin", "Origin": ORIGIN})
            for status, details, expected, label in (
                ("synced", {"app": "synced", "pipe": "synced"}, "success", "반영 완료"),
                ("partial_sync", {"app": "synced", "pipe": "unreachable"}, "warning", "연결 불가"),
                ("synced", {"app": "synced", "pipe": "stale"}, "warning", "최신 상태 아님"),
                ("synced", {}, "warning", "확인 필요"),
            ):
                with self.subTest(status=status, details=details):
                    response = client.get(PAGE)
                    self.assertEqual(response.status_code, 200)
                    self.assertIn(f'status-dot is-{expected}">it_service</span>', response.text)
                    self.assertIn(label, response.text)
                    self.assertEqual('id="pack-switch-form"' in response.text, expected == "success")
                    directory = response.text.split('<section id="department-list"', 1)[1].split("</section>", 1)[0]
                    self.assertIn("활성 상태 미연동", directory)
                    self.assertIn("인사", directory)
                    self.assertNotIn('is-success">활성</span>', directory)

    def test_reauth_before_put_and_no_resubmit(self):
        actions = []
        rejected = None
        get_state = "synced"

        def api(req):
            path = req.url.path
            if path == "/api/v1/ui/context":
                return httpx.Response(200, json={"authenticated": True, "departments": {}})
            if path == "/api/v1/auth/me":
                return httpx.Response(200, json={"role": "admin", "name": "fixture"})
            if path == "/admin/v1/packs":
                self.assertEqual(req.method, "GET")
                self.assertNotIn("X-Pack-Reauth", req.headers)
                return httpx.Response(200, json={"active_pack": "it_service", "available_packs": ["retail"],
                                                 "status": get_state, "sync_details": (
                                                     {"app": "synced", "pipe": "synced"} if get_state == "synced"
                                                     else {"pipe": "stale"})})
            self.assertEqual(req.headers["Origin"], ORIGIN)
            actions.append((req.method, path))
            if path == "/admin/v1/packs/reauth":
                if json.loads(req.content)["password"] != "fixture":
                    return httpx.Response(401, json={"error": {"code": "DENIED", "message": "x", "trace_id": "t"}})
                return httpx.Response(200, json={"grant": "g" * 43})
            self.assertEqual(req.headers["X-Pack-Reauth"], "g" * 43)
            if rejected:
                return httpx.Response(409, json={"error": {"code": "CONFLICT", "trace_id": "t",
                                                            "message": rejected}})
            self.assertEqual(json.loads(req.content), {"active_pack": "retail", "reason": None})
            return httpx.Response(200, json={"active_pack": "retail", "status": "synced",
                                             "warnings": ["WARN:PII_IN_REASON", "untrusted"]})

        with patch.dict(os.environ, WEB_LOCAL_LOGIN_ENABLED="true"):
            web = create_app(api_origin="https://app.test", public_origin=ORIGIN, transport=httpx.MockTransport(api))
        with TestClient(web, base_url=ORIGIN, client=("198.51.100.15", 443)) as client:
            client.headers.update({"Cookie": f"{SESSION_COOKIE}=admin", "Origin": ORIGIN})

            def form(password):
                nonce = re.search('name="nonce" value="([^"]+)"', client.get(PAGE).text)[1]
                return dict(nonce=nonce, password=password, active_pack="retail")

            self.assertEqual(client.post(PACK, data=form("wrong")).status_code, 403)
            self.assertEqual(actions, [("POST", "/admin/v1/packs/reauth")])
            get_state = "partial_sync"
            status = client.get(PACK)
            self.assertEqual(status.json(), {"active_pack": "it_service", "status": "partial_sync",
                                             "sync_details": {"pipe": "stale"}})
            self.assertIn("no-store", status.headers["Cache-Control"])
            get_state = "synced"
            data = form("fixture")
            self.assertEqual(client.post(PACK, data=data, headers={"Origin": "https://other.test"}).status_code, 403)
            response = client.post(PACK, data=data)
            self.assertEqual(response.status_code, 200)
            self.assertNotIn("g" * 43, response.text)
            self.assertEqual(response.json()["warnings"], ["WARN:PII_IN_REASON"])
            self.assertEqual(client.post(PACK, data=data).status_code, 403)
            self.assertEqual(actions[1:], [("POST", "/admin/v1/packs/reauth"), ("PUT", "/admin/v1/packs/active")])
            for rejected in ("최근 검증 기준을 충족한 평가 결과가 없어 강제 전환 사유가 필요합니다.",
                             "보안 검증(ACL 누수 또는 법령 혼입)에 위반된 팩으로는 전환할 수 없습니다.",
                             "검증 게이트 강제 모드에서는 평가 기준을 충족하지 못한 팩으로 전환할 수 없습니다.",
                             "untrusted"):
                conflict = client.post(PACK, data=form("fixture"))
                self.assertEqual(conflict.status_code, 409)
                if rejected == "untrusted":
                    self.assertNotIn(rejected, conflict.text)
                else:
                    self.assertEqual(conflict.json()["message"], rejected)
