"""감사 로그 조회 · CSV(audit_logs.md, 감사 조회 계획 v0.3 6절)를 실제 rag_app 로그인과 v2.4 분기 파티션으로 확인."""
import asyncio
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from uuid import UUID

import asyncpg
from fakes import settings_snapshot
import pytest
from integration_accounts import ISOLATED_LOGIN
from test_api_rate_limits import FIN, HR, http, isolated_db, role_pool, user

from rag_api import main
from rag_api.audit import view
from rag_shared.auth_context import get_auth_context
from rag_shared.policy_settings import DEFAULTS

LIST, EXPORT = "/admin/v1/audit-logs", "/admin/v1/audit-logs/export"
NOW = datetime(2026, 12, 20, 3, tzinfo=UTC)
FORMULA = UUID(int=2003)
TIE = datetime(2026, 12, 2, 7, 20, 11, 123456, tzinfo=UTC)
ANSWER = "qa-" + "1" * 32


def log_id(n):
    return str(UUID(int=n))


ROWS = [  # (번호, 액션, UTC 시각, 행위자, 대상, detail)
    (1, "doc_view", TIE, FIN, None, {"doc_id": "IT-FIN-008", "other_dept": None, "trace_id": "api-old"}),
    (2, "acl_denied", TIE, HR, None, {"doc_id": "IT-FIN-008", "reason": "role_required", "trace_id": "api-x"}),
    (3, "acl_denied", TIE, HR, None, {"doc_id": "IT-HR-001", "reason": "not_found", "trace_id": "api-y"}),
    (4, "doc_expire", datetime(2026, 11, 1, 15, tzinfo=UTC), None, None, {"doc_id": "IT-FIN-008"}),  # 추적 ID 없음
    (5, "audit_log_view", datetime(2026, 12, 1, tzinfo=UTC), FIN, None, {"from": "2026-11-01", "to": "2026-11-30"}),
    (6, "approve", datetime(2026, 11, 20, tzinfo=UTC), FIN, HR, {}),
    (7, "doc_reject", datetime(2026, 10, 1, 15, tzinfo=UTC), FORMULA, None, {"doc_id": "=1+2", "reason": "근거 빠짐"}),  # KST 10-02 00:00
    (8, "doc_view", datetime(2026, 12, 2, 14, 59, 59, 999999, tzinfo=UTC), FIN, None, {}),  # KST 12-02 마지막 순간
    (9, "doc_view", datetime(2026, 12, 2, 15, tzinfo=UTC), FIN, None, {}),  # KST 12-03 00:00
    (10, "doc_view", datetime(2027, 1, 5, tzinfo=UTC), FIN, None, {}),  # 2027_q1 파티션
    (11, "doc_reject", datetime(2026, 12, 5, tzinfo=UTC), None, None, {"doc_id": "IT-HR-001", "reason": "role_required"}),  # 같은 reason 글, 다른 액션
    (12, "qa_answer", datetime(2026, 12, 3, 1, tzinfo=UTC), FIN, None, {"trace_id": ANSWER, "answered_at": "2026-12-03T10:00:00.000+09:00", "result": "answered", "llm": "local", "docs": [
        {"doc_id": doc, "version_id": log_id(1), "security_level": "A", "shown": shown, "sent": True}
        for doc, shown in (("IT-HR-001", True), ("IT-FIN-00", False), ("IT-FIN-008-X", True))]}),
]
ACCOUNT_ACL = """
SELECT has_column_privilege('rag_app', 'user_account', 'name', 'SELECT') AND has_column_privilege('rag_app', 'user_account', 'dept_code', 'SELECT')
   AND has_column_privilege('rag_app', 'user_account', 'role', 'SELECT') AND has_table_privilege('rag_app', 'auth_audit_log', 'SELECT')
   AND has_any_column_privilege('rag_app', 'auth_audit_log', 'INSERT')
   AND NOT has_table_privilege('rag_app', 'auth_audit_log', 'UPDATE') AND NOT has_table_privilege('rag_app', 'auth_audit_log', 'DELETE')
"""


class FailCommit:
    """실제 트랜잭션 본문을 돌린 뒤 커밋 대신 되돌리고 커밋 실패를 냄."""

    def __init__(self, pool):
        self.pool = pool

    @asynccontextmanager
    async def acquire(self):
        async with self.pool.acquire() as conn:
            yield self.Connection(conn)

    class Connection:
        def __init__(self, conn):
            self.conn = conn

        def __getattr__(self, name):
            return getattr(self.conn, name)

        @asynccontextmanager
        async def transaction(self, **kwargs):
            tx = self.conn.transaction(**kwargs)
            await tx.start()
            try:
                yield
            finally:
                await tx.rollback()
            raise asyncpg.SerializationError("synthetic commit failure")


@pytest.fixture
def clock(monkeypatch):
    state = {"now": NOW}

    class Fixed(datetime):
        @classmethod
        def now(cls, tz=None):
            return state["now"].astimezone(tz)

    monkeypatch.setattr(view, "datetime", Fixed)
    return state


async def seed(owner):
    await owner.execute("INSERT INTO user_account (user_id,login_id,name,requested_dept_code,dept_code,role,status,approved_at)"
                        " VALUES ($1,$2,'=HYPERLINK(1)','FIN','FIN','employee','active',now())",
                        FORMULA, ISOLATED_LOGIN["audit_formula"])
    await owner.executemany(
        "INSERT INTO auth_audit_log (log_id, action, created_at, actor_user_id, target_user_id, detail_json, ip_address)"
        " VALUES ($1, $2, $3, $4, $5, $6::jsonb, $7)",
        [(UUID(int=n), action, at, actor, target, json.dumps(detail, ensure_ascii=False), "192.0.2.9" if n == 1 else None)
         for n, action, at, actor, target, detail in ROWS])


def test_audit_logs_scope_period_filters_pages_and_csv(clock, monkeypatch):
    async def run():
        async with isolated_db() as db, role_pool(db, "rag_app") as pool:
            owner = db.owner
            assert list(await pool.fetchrow("SELECT session_user, current_user")) == ["rag_app", "rag_app"]
            assert await owner.fetchval(ACCOUNT_ACL)
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await pool.fetch("SELECT password_hash FROM user_account")
            await seed(owner)
            ctx = user(role="ADMIN")
            app = main.create_app()
            app.state.pool, app.state.active_pack = pool, "it_service"

            async def auth():
                return ctx

            app.dependency_overrides[get_auth_context] = auth

            async def audits(trace):
                return await owner.fetch("SELECT action, actor_user_id, target_user_id, ip_address, detail_json::text AS detail"
                                         " FROM auth_audit_log WHERE detail_json->>'trace_id' = $1", trace)

            async with http(app) as api:
                async def ok(path=LIST, **params):
                    response = await api.get(path, params={"from": "2026-10-02", "to": "2026-12-10", **params})
                    assert response.status_code == 200, response.text
                    if path == LIST:
                        trace = response.json()["trace_id"]
                    else:
                        trace = json.loads((await owner.fetchval(
                            "SELECT detail_json::text FROM auth_audit_log WHERE action = 'audit_log_view'"
                            " ORDER BY created_at DESC LIMIT 1")))["trace_id"]
                    rows = await audits(trace)
                    assert len(rows) == 1 and rows[0]["action"] == "audit_log_view" and rows[0]["actor_user_id"] == FIN
                    return response, json.loads(rows[0]["detail"])

                async def refused(status, field=None, path=LIST, **params):
                    response = await api.get(path, params={"from": "2026-10-02", "to": "2026-12-10", **params})
                    assert response.status_code == status, response.text
                    error = response.json()["error"]
                    assert error.get("field") == field and not await audits(error["trace_id"])
                    return error

                # 권한: ADMIN 만, 승인 전 · 거절 · 부서 관리자는 결과도 감사도 없음
                for changes, code in (({"role": "DEPT_MANAGER"}, "ROLE_REQUIRED"), ({"status": "PENDING"}, "ACCOUNT_PENDING"),
                                      ({"status": "REJECTED"}, "ACCOUNT_REJECTED")):
                    ctx = user(**{"role": "ADMIN", **changes})
                    for path in (LIST, EXPORT):
                        assert (await refused(403, path=path))["code"] == code
                ctx = user(role="ADMIN")

                # 기간: 가장 오래된 분기의 한국 날짜 첫날부터
                await ok(**{"from": "2026-10-01"})
                await refused(422, "from", **{"from": "2026-09-30"})
                await refused(422, "from", path=EXPORT, **{"from": "2026-09-30"})
                await refused(422, "to", **{"from": "2025-12-19", "to": "2026-12-20"})  # 367일
                await refused(422, "from", **{"from": "2025-12-20", "to": "2026-12-20"})  # 366일은 기간 검사를 지나 분기 밖
                await refused(422, "to", **{"to": "2026-12-21"})  # 미래 날짜(KST 오늘 뒤)
                for params, field in (({"action": "doc_view,unknown"}, "action"), ({"reason": "other"}, "reason"),
                                      ({"actor_user_id": "x"}, "actor_user_id"), ({"to": "2026-12-1"}, "to"),
                                      ({"cursor": "2026-12-11T09:00:00.000000|" + log_id(1)}, "cursor"),
                                      ({"cursor": "2026-12-02T07:20:11.123456Z|" + log_id(1)}, "cursor"),  # 예전 UTC 커서
                                      ({"limit": 501}, "limit")):
                    await refused(422, field, **params)
                await refused(422, "reason", action="doc_reject", reason="role_required")
                await refused(422, "reason", path=EXPORT, action="doc_reject", reason="role_required")
                response, _ = await ok(to="2026-12-02")
                ids = [item["log_id"] for item in response.json()["logs"]]
                assert ids == [log_id(8), log_id(3), log_id(2), log_id(1), log_id(5), log_id(6), log_id(4), log_id(7)]

                # 응답 모양: 시각 +09:00, 행위자 현재 계정 값, 사람 없는 기록은 null
                body = {item["log_id"]: item for item in response.json()["logs"]}
                assert body[log_id(1)]["created_at"] == "2026-12-02T16:20:11.123456+09:00"
                assert body[log_id(1)]["actor"] == {"user_id": str(FIN), "name": ISOLATED_LOGIN["d1_fin"], "dept_code": "FIN",
                                                    "role": "dept_manager"}
                assert body[log_id(1)]["ip_address"] == "192.0.2.9" and body[log_id(6)]["target_user_id"] == str(HR)
                assert body[log_id(4)]["actor"] is None and body[log_id(4)]["detail"] == {"doc_id": "IT-FIN-008"}

                # 같은 시각 세 행도 두 쪽에 걸쳐 빠짐없이, 쪽마다 감사 한 행
                pages, cursor = [], None
                while True:
                    response, detail = await ok(to="2026-12-02", limit=2, **({"cursor": cursor} if cursor else {}))
                    assert "cursor" not in detail and "limit" not in detail
                    pages.append([item["log_id"] for item in response.json()["logs"]])
                    if not (cursor := response.json()["next_cursor"]):
                        break
                assert sum(pages, []) == ids and [len(page) for page in pages] == [2, 2, 2, 2]

                # 필터
                for params, want in (({"actor_user_id": str(HR)}, [3, 2]), ({"target_user_id": str(HR)}, [6]),
                                     ({"doc_id": "IT-FIN-008"}, [2, 1, 4]), ({"doc_id": "IT-HR-001"}, [11, 12, 3]), ({"doc_id": "IT-FIN-00"}, [12]),
                                     ({"doc_id": "IT-HR-001", "actor_user_id": str(FIN)}, [12]), ({"trace_id": ANSWER}, [12]), ({"trace_id": "qa-" + "2" * 32}, []), ({"reason": "role_required,header_unreadable"}, [2]),
                                     ({"action": "doc_expire,approve"}, [6, 4]), ({"action": "login"}, [])):
                    response, detail = await ok(**params)
                    assert [item["log_id"] for item in response.json()["logs"]] == [log_id(n) for n in want], params
                    assert response.json()["next_cursor"] is None
                    asked = {"searched_trace_id" if name == "trace_id" else name: value for name, value in params.items()}
                    assert detail == {"from": "2026-10-02", "to": "2026-12-10", **asked, "trace_id": detail["trace_id"]}

                # 이번 감사 행만 빠지고 이전 audit_log_view(추적 ID 없는 행 포함)는 나옴. 오늘 쓴 감사는 DB 시각이라 오늘 날짜로 봄
                today = await owner.fetchval("SELECT (now() AT TIME ZONE 'Asia/Seoul')::date")
                clock["now"] = await owner.fetchval("SELECT now()")
                written = await owner.fetchval("SELECT count(*) FROM auth_audit_log WHERE action = 'audit_log_view'")
                response, detail = await ok(**{"from": today.isoformat(), "to": today.isoformat(), "action": "audit_log_view"})
                logs = response.json()["logs"]
                assert len(logs) == written - 1 and detail["trace_id"] not in {item["detail"].get("trace_id") for item in logs}
                response, _ = await ok(action="audit_log_view")
                assert [item["log_id"] for item in response.json()["logs"]] == [log_id(5)]

                # 분기 걸침(2027_q1 이 붙어 있음)과 붙지 않은 분기
                clock["now"] = datetime(2027, 2, 1, tzinfo=UTC)
                response, _ = await ok(**{"from": "2026-12-20", "to": "2027-01-10", "action": "doc_view"})
                assert [item["log_id"] for item in response.json()["logs"]] == [log_id(10)]
                await refused(422, "from", **{"from": "2026-07-01", "to": "2026-12-01"})
                clock["now"] = NOW

                # CSV: BOM · 파일 이름 · 열 순서 · 인용 · 수식 방어 · export 감사
                response, detail = await ok(EXPORT, to="2026-12-02", action="doc_reject,doc_view")
                assert detail["export"] is True and detail["action"] == "doc_reject,doc_view"
                assert response.headers["content-type"] == "text/csv; charset=utf-8"
                assert response.headers["content-disposition"] == 'attachment; filename="audit_2026-10-02_2026-12-02.csv"'
                assert response.content.startswith(b"\xef\xbb\xbf")
                lines = response.content.decode("utf-8-sig").splitlines()
                assert lines[0] == "created_at,action,actor_user_id,actor_name,actor_dept,target_user_id,ip_address,detail"
                assert lines[1].startswith("2026-12-02T23:59:59.999999+09:00,doc_view,")
                assert lines[2] == (f'2026-12-02T16:20:11.123456+09:00,doc_view,{FIN},{ISOLATED_LOGIN["d1_fin"]},FIN,,192.0.2.9,'
                                    '"{""doc_id"": ""IT-FIN-008"", ""trace_id"": ""api-old"", ""other_dept"": null}"')
                assert lines[3] == (f'2026-10-02T00:00:00+09:00,doc_reject,{FORMULA},\'=HYPERLINK(1),FIN,,,'
                                    '"{""doc_id"": ""=1+2"", ""reason"": ""근거 빠짐""}"') and len(lines) == 4

                # 상한: 기본 100,000, 작은 상한에서 상한 행은 받고 상한 + 1 은 감사까지 되돌림
                limits = DEFAULTS["request_limits"]
                assert limits.audit_export_max_rows == 100000
                app.state.settings_snapshot = settings_snapshot(request_limits=limits.model_copy(update={"audit_export_max_rows": 3}))
                response, _ = await ok(EXPORT, to="2026-12-02", action="doc_reject,doc_view")
                assert len(response.content.decode("utf-8-sig").splitlines()) == 4
                await refused(422, "to", path=EXPORT, to="2026-12-02")
                del app.state.settings_snapshot

                # 커밋 실패: 성공 머리글 · CSV 없이 503, 파일은 닫힘, 감사 없음
                files, real = [], view.write_csv

                async def keep(*args):
                    files.append(await real(*args))
                    return files[-1]

                monkeypatch.setattr(view, "write_csv", keep)
                app.state.pool = FailCommit(pool)
                error = await refused(503, path=EXPORT)
                assert error["code"] == "SERVICE_UNAVAILABLE" and files[0].closed
                await refused(503)
                app.state.pool = pool

                # 감사 INSERT 권한 회수(42501): 두 경로 503, 결과 없음
                before = await owner.fetchval("SELECT count(*) FROM auth_audit_log")
                await owner.execute("REVOKE INSERT ON auth_audit_log FROM rag_app")
                for path in (LIST, EXPORT):
                    response = await api.get(path, params={"from": "2026-10-02", "to": "2026-12-10"})
                    assert (response.status_code, response.json()["error"]["code"]) == (503, "SERVICE_UNAVAILABLE")
                    assert "logs" not in response.json() and "content-disposition" not in response.headers
                assert await owner.fetchval("SELECT count(*) FROM auth_audit_log") == before

    asyncio.run(run())
