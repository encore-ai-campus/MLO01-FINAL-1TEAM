"""감사 로그 조회 · CSV(audit_logs.md, 감사 조회 계획 v0.3): 계약 · 기간 판정 · SQL 모양 · 두 경로 응답(DB 없이 가짜 연결)."""
import asyncio
import json
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from uuid import UUID

import asyncpg
import pytest
from asgi_client import request
from fakes import settings_snapshot
from feature_rules import without

from rag_api.audit import view
from rag_api.audit.redact import AuditRedactor
from rag_api.auth.context import AuthContext
from rag_api.contracts.audit_logs import AuditLogQuery, audit_cursor
from rag_api.contracts.common import ApiError, cursor_time
from rag_api.main import create_app
from rag_shared import audit
from rag_shared.current_version import KST, kst_range_unconvertible
from rag_shared.policy.document_view import reader
from rag_shared.policy_settings import DEFAULTS, parse_setting

pytestmark = pytest.mark.usefixtures("open_accounts")

NOW = datetime(2026, 12, 20, 3, tzinfo=UTC)
LIMITS = DEFAULTS["request_limits"]
ADMIN = UUID(int=1)
OWN = UUID(int=999)
Q4 = (datetime(2026, 10, 1, tzinfo=KST), datetime(2027, 1, 1, tzinfo=KST))
Q1 = (datetime(2027, 1, 1, tzinfo=KST), datetime(2027, 4, 1, tzinfo=KST))
LIST, EXPORT = "/admin/v1/audit-logs", "/admin/v1/audit-logs/export"


def row(n, *, actor=ADMIN, name="관리자", action="doc_view"):
    return {"log_id": UUID(int=n), "created_at": datetime(2026, 12, 2, 7, 20, 11, tzinfo=UTC), "action": action,
            "actor_user_id": actor, "actor_name": name if actor else None, "actor_dept": "FIN" if actor else None,
            "actor_role": "admin" if actor else None, "target_user_id": None, "ip_address": None,
            "detail_json": json.dumps({"doc_id": "IT-FIN-008", "trace_id": "adm-x"})}


class FakeConn:
    def __init__(self, rows=(), fail=None, commit_error=None, ranges=(Q4, Q1)):
        self.rows, self.fail, self.commit_error, self.ranges = list(rows), fail, commit_error, ranges
        self.audits, self.queries, self.outcome = [], [], None

    @asynccontextmanager
    async def transaction(self, **_):
        try:
            yield
        except BaseException:
            self.outcome = "rollback"
            raise
        if self.commit_error:
            self.outcome = "rollback"
            raise self.commit_error
        self.outcome = "commit"

    async def fetch(self, sql, *args):
        if "pg_inherits" in sql:  # audit.partition_ranges: 붙은 파티션 하나하나(보관 범위 카탈로그는 이 한 번만, fetchrow 없음)
            return [{"lo": lo, "hi": hi} for lo, hi in self.ranges]
        self.queries.append((sql, args))
        return self.rows

    async def fetchval(self, sql, *args):
        if self.fail:
            raise self.fail
        self.audits.append(args)
        return OWN

    def cursor(self, sql, *args):
        self.queries.append((sql, args))

        async def rows():
            for item in self.rows:
                yield item
        return rows()


class FakePool:
    def __init__(self, conn):
        self.conn, self.acquired = conn, 0

    @asynccontextmanager
    async def acquire(self):
        self.acquired += 1
        yield self.conn


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    state = {"now": NOW}

    class Fixed(datetime):
        @classmethod
        def now(cls, tz=None):
            return state["now"].astimezone(tz)

    monkeypatch.setattr(view, "datetime", Fixed)
    return state


def app_with(conn, role="ADMIN", principal="user", export_rows=None):
    async def resolver(_request):
        if principal == "anonymous":
            return AuthContext(principal_type="anonymous", active_pack="it_service", snapshot_at=NOW)
        return AuthContext(principal_type="user", user_id=ADMIN, status="ACTIVE", role=role, dept_code="FIN",
                           active_pack="it_service", snapshot_at=NOW)

    app = create_app(auth_resolver=resolver)
    app.state.pool, app.state.active_pack = (FakePool(conn) if conn else None), "it_service"
    if export_rows is not None:
        app.state.settings_snapshot = settings_snapshot(request_limits=LIMITS.model_copy(update={"audit_export_max_rows": export_rows}))
    return app


def query(**kw):
    return AuditLogQuery.model_validate({"from": "2026-12-01", "to": "2026-12-02", **kw})


def test_window_is_kst_inclusive_and_bounded_by_to():
    assert query().window(366) == (datetime(2026, 12, 1, tzinfo=KST), datetime(2026, 12, 3, tzinfo=KST))
    assert query(**{"from": "2026-01-01", "to": "2027-01-01"}).window(366)[1] == datetime(2027, 1, 2, tzinfo=KST)
    assert query(reason="role_required").window(366) == query(action="doc_reject,acl_denied", reason="not_found").window(366)
    with pytest.raises(ApiError) as exc:
        query(action="doc_reject", reason="role_required").window(366)
    assert exc.value.extra == {"field": "reason"}
    for bad in ({"from": "2026-01-01", "to": "2027-01-02"}, {"from": "2026-12-03"}):
        with pytest.raises(ApiError) as exc:
            query(**bad).window(366)
        assert exc.value.extra == {"field": "to"}


def test_filters_conditions_and_unknown_values():
    q = query(action="doc_view, acl_denied,doc_view", reason="role_required", actor_user_id=str(ADMIN), doc_id="IT-1")
    assert q.action == "doc_view,acl_denied" and q.filters()["action"] == ["doc_view", "acl_denied"]
    assert q.conditions() == {"from": "2026-12-01", "to": "2026-12-02", "action": "doc_view,acl_denied",
                              "reason": "role_required", "actor_user_id": str(ADMIN), "doc_id": "IT-1"}
    assert q.filters()["actor_user_id"] == ADMIN
    traced = query(trace_id="qa-" + "0" * 32)
    assert traced.filters() == {"trace_id": "qa-" + "0" * 32}
    assert traced.conditions() == {"from": "2026-12-01", "to": "2026-12-02", "searched_trace_id": "qa-" + "0" * 32}  # 조회 요청의 번호와 섞이지 않음
    assert query(action="policy_update,ojt_update").filters()["action"] == ["policy_update", "ojt_update"]  # D8
    for bad in ({"action": "doc_view,nope"}, {"reason": "other"}, {"from": "2026-12-1"}, {"limit": 0}, {"trace_id": "qa-1"},
                {"actor_user_id": "x"}):
        with pytest.raises(ValueError):
            query(**bad)


def test_cursor_round_trip_shape_and_window():
    start, end = query().window(366)
    stamp = datetime(2026, 12, 1, 0, 0, 0, 5, tzinfo=UTC)
    cursor = audit_cursor(stamp, OWN)
    assert cursor == f"2026-12-01T09:00:00.000005|{OWN}" and len(cursor) <= 64  # 한국 시각, 시간대 표기 없음
    assert query(cursor=cursor).cursor_key(start, end) == (stamp, OWN)
    assert query(cursor=cursor).cursor_key(start, end)[0].utcoffset() == timedelta(hours=9)
    assert cursor_time("0001-01-01T09:00:00.000000") == datetime(1, 1, 1, tzinfo=UTC)
    with pytest.raises(OverflowError):  # UTC 로 서기 1년 전: asyncpg 가 못 보냄
        cursor_time("0001-01-01T08:59:59.999999")
    old_z = f"2026-12-01T00:00:00.000005Z|{OWN}"  # 바꾸기 전 UTC 커서: 같은 시각이어도 받지 않음
    for bad in (old_z, cursor.replace(".000005", ""), audit_cursor(end, OWN), "x|y",
                cursor[:-1] + "|", cursor.replace("|", "")):
        with pytest.raises(ApiError) as exc:
            query(cursor=bad).cursor_key(start, end)
        assert exc.value.extra == {"field": "cursor"}


def test_outside_field_uses_attached_quarters_only():
    def field(start, end, ranges=(Q4, Q1), now=NOW):
        kept = (min(lo for lo, _ in ranges), max(hi for _, hi in ranges)) if ranges else None
        return view.outside_field(kept, list(ranges), (start, end), now)

    end_of_today = datetime(2026, 12, 20, 15, tzinfo=UTC)  # NOW 의 KST 내일 00:00
    assert field(Q4[0] - timedelta(days=1), end_of_today) == "from"
    assert field(Q4[0], end_of_today, ranges=((datetime(2026, 10, 1, tzinfo=UTC), Q4[1]),)) == "from"  # 앞 9시간이 비면 첫날은 PG 밖
    assert field(Q4[0], end_of_today) is None
    assert field(Q4[0], datetime(2026, 12, 21, 15, tzinfo=UTC)) == "to"  # 미래 날짜(KST 내일)
    jan = datetime(2027, 2, 1, tzinfo=UTC)
    assert field(datetime(2026, 12, 20, tzinfo=UTC), datetime(2027, 1, 10, tzinfo=UTC), now=jan) is None  # 분기 걸침
    assert field(datetime(2026, 12, 20, tzinfo=UTC), datetime(2027, 1, 10, tzinfo=UTC), ranges=(Q4,), now=jan) == "to"
    assert field(datetime(2027, 1, 5, tzinfo=UTC), datetime(2027, 1, 10, tzinfo=UTC), ranges=(Q4,), now=jan) == "from"
    year_ago = datetime(2026, 1, 1, tzinfo=KST)  # 지금 분기와 앞 3분기
    assert field(year_ago, end_of_today, ranges=((year_ago, Q4[0]), Q4)) is None
    # 보이는 범위 = 실제 PG 보관(계획 1.4): 이관 전이라 5번째 분기가 붙어 있으면 보이고, 떼어 내면 from
    fifth = datetime(2025, 10, 1, tzinfo=KST)
    assert field(fifth, end_of_today, ranges=((fifth, Q4[0]), Q4)) is None
    assert field(fifth, end_of_today, ranges=((year_ago, Q4[0]), Q4)) == "from"
    assert field(Q4[0], end_of_today, ranges=()) == "from"  # 정규 파티션 없음
    gap = ((year_ago, datetime(2026, 4, 1, tzinfo=UTC)), Q4)  # 가운데 2026 Q2 · Q3 를 떼어 냄
    assert field(year_ago, end_of_today, ranges=gap) == "to"  # 빈 분기를 빈 결과로 보이지 않음
    assert field(datetime(2026, 5, 1, tzinfo=UTC), end_of_today, ranges=gap) == "from"  # 시작이 빈 분기 안


def test_gap_between_attached_partitions_is_422_without_audit():
    conn = FakeConn(ranges=((datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 4, 1, tzinfo=UTC)), Q4))
    res = request(app_with(conn), "GET", LIST, params={"from": "2026-03-02", "to": "2026-12-01"})
    assert (res.status_code, res.json()["error"]["field"]) == (422, "to") and conn.audits == []


@pytest.mark.parametrize("to, ranges, status", [
    ("2027-01-01", (Q4, Q1), 200),  # KST 오늘: 다음 분기 파티션이 붙어 있으면 받음
    ("2027-01-02", (Q4, Q1), 422),  # KST 내일
    ("2027-01-01", (Q4,), 422),  # 다음 분기 파티션이 없음
])
def test_new_kst_quarter_morning_accepts_today_only_when_partition_attached(clock, to, ranges, status):
    clock["now"] = datetime(2026, 12, 31, 20, tzinfo=UTC)  # KST 2027-01-01 05:00, UTC 는 아직 Q4
    conn = FakeConn(ranges=ranges)
    res = request(app_with(conn), "GET", LIST, params={"from": "2026-12-31", "to": to})
    assert res.status_code == status, res.text
    if status == 422:
        assert res.json()["error"]["field"] == "to" and conn.audits == []


def test_logs_sql_binds_every_value():
    after = (datetime(2026, 12, 1, tzinfo=UTC), UUID(int=5))
    q = audit.LogQuery(*Q4, {"action": ["doc_view"], "reason": ["not_found"], "actor_user_id": ADMIN,
                             "target_user_id": UUID(int=3), "doc_id": "IT-1", "trace_id": "T-1"}, OWN, 101, after)
    sql, args = audit._logs_sql(q)
    assert "a.action = 'acl_denied' AND a.detail_json->>'reason' = ANY($5::text[])" in sql
    assert "a.log_id <> $3" in sql and "(a.created_at, a.log_id) < ($12, $13)" in sql and sql.rstrip().endswith("LIMIT $14")
    assert args == [*Q4, OWN, ["doc_view"], ["not_found"], ADMIN, UUID(int=3), "IT-1", "IT-1", "IT-1", "T-1", *after, 101]
    assert "IT-1" not in sql and "T-1" not in sql


def test_list_audits_first_excludes_own_row_and_pages():
    conn = FakeConn([row(3), row(2, actor=None), row(1)])
    res = request(app_with(conn), "GET", LIST, params={"from": "2026-12-01", "to": "2026-12-02", "limit": 2,
                                                       "action": "doc_view"})
    assert res.status_code == 200, res.text
    assert res.headers["cache-control"] == "private, no-store"
    body = res.json()
    assert [item["log_id"] for item in body["logs"]] == [str(UUID(int=3)), str(UUID(int=2))]
    assert body["logs"][0]["created_at"] == "2026-12-02T16:20:11+09:00"
    assert body["logs"][0]["actor"] == {"user_id": str(ADMIN), "name": "관리자", "dept_code": "FIN", "role": "admin"}
    assert body["logs"][1]["actor"] is None and body["logs"][0]["detail"]["doc_id"] == "IT-FIN-008"
    assert body["next_cursor"] == audit_cursor(row(2)["created_at"], UUID(int=2))
    action, actor, target, detail, ip = conn.audits[0]
    assert (action, actor, target, ip) == ("audit_log_view", ADMIN, None, "127.0.0.1")
    assert json.loads(detail) == {"from": "2026-12-01", "to": "2026-12-02", "action": "doc_view",
                                  "trace_id": body["trace_id"]}
    assert conn.queries[0][1][2] == OWN and conn.queries[0][1][-1] == 3 and conn.outcome == "commit"


def test_query_errors_carry_field_and_skip_db():
    conn = FakeConn()
    for params, field in (({"to": "2026-12-02"}, "from"), ({"from": "2026-12-01", "to": "12/02"}, "to"),
                          ({"from": "2026-12-01", "to": "2026-12-02", "action": "x"}, "action"),
                          ({"from": "2026-12-01", "to": "2026-12-02", "limit": 501}, "limit"),
                          ({"from": "2026-12-01", "to": "2026-12-02", "cursor": "x|y"}, "cursor"),
                          ({"from": "2026-12-01", "to": "2026-12-02", "action": "doc_reject", "reason": "role_required"}, "reason"),
                          ({"from": "2025-12-01", "to": "2026-12-02"}, "to"),
                          ({"from": "2026-09-30", "to": "2026-12-02"}, "from")):
        res = request(app_with(conn), "GET", LIST, params=params)
        assert (res.status_code, res.json()["error"]["field"]) == (422, field), (params, res.text)
    res = request(app_with(conn), "GET", EXPORT, params={"from": "2026-12-01", "to": "2026-12-02", "reason": "x"})
    assert (res.status_code, res.json()["error"]["field"]) == (422, "reason")
    assert conn.audits == [] and conn.queries == []


@pytest.mark.parametrize("path", [LIST, EXPORT])
@pytest.mark.parametrize(("day", "field"), [("0001-01-01", "from"), ("9999-12-31", "to")])
def test_end_dates_without_utc_are_422_before_db(path, day, field):
    app = app_with(conn := FakeConn([row(1)]))
    res = request(app, "GET", path, params={"from": day, "to": day})
    error = res.json()["error"]
    assert (res.status_code, error["code"], error["field"]) == (422, "VALIDATION_FAILED", field), res.text
    assert app.state.pool.acquired == 0 and conn.audits == [] and conn.queries == []
    assert res.headers["content-type"] == "application/json" and "content-disposition" not in res.headers


def test_dates_next_to_the_ends_convert_and_missing_side_is_skipped():
    assert query(**{"from": "0001-01-02", "to": "0001-01-02"}).window(366) == (
        datetime(1, 1, 2, tzinfo=KST), datetime(1, 1, 3, tzinfo=KST))
    assert query(**{"from": "9999-12-30", "to": "9999-12-30"}).window(366) == (
        datetime(9999, 12, 30, tzinfo=KST), datetime(9999, 12, 31, tzinfo=KST))
    assert (kst_range_unconvertible(date.min, None), kst_range_unconvertible(None, date.max)) == ("start", "end")
    assert kst_range_unconvertible(None, None) is None


@pytest.mark.parametrize("path", [LIST, EXPORT])
def test_admin_only_and_audit_refusal_is_503(path):
    res = request(app_with(None, principal="anonymous"), "GET", path, params={"from": "x"})
    assert (res.status_code, res.json()["error"]["code"]) == (401, "UNAUTHENTICATED")
    res = request(app_with(None, role="DEPT_MANAGER"), "GET", path, params={"from": "2026-12-01", "to": "2026-12-02"})
    assert (res.status_code, res.json()["error"]["code"]) == (403, "ROLE_REQUIRED")
    off = app_with(conn := FakeConn([row(1)]))  # 설정에 view_audit 의 줄이 없음: ADMIN 도 403, 감사 없음
    off.state.settings_snapshot = settings_snapshot(feature_permissions=without("view_audit"))
    res = request(off, "GET", path, params={"from": "2026-12-01", "to": "2026-12-02"})
    assert (res.status_code, res.json()["error"]["code"]) == (403, "ROLE_REQUIRED") and conn.audits == []
    conn = FakeConn([row(1)], fail=asyncpg.InsufficientPrivilegeError("denied"))
    res = request(app_with(conn), "GET", path, params={"from": "2026-12-01", "to": "2026-12-02"})
    assert (res.status_code, res.json()["error"]["code"]) == (503, "SERVICE_UNAVAILABLE")
    assert conn.queries == [] and conn.outcome == "rollback"


def test_details_go_only_to_people_who_pass_or_see_every_document():
    """시스템 관리자 · 전사 관리자(19차 83줄)와 A급까지 모두 보는 사람. 모든 부서를 봐도 A급이 닫혀 있으면 아님."""
    every = {"rules": [{"who": {"roles": ["EMPLOYEE"]}, "allowed_depts": "all"}], "hide_answers_citing_levels": []}
    roles = {"roles": {**DEFAULTS["roles"].model_dump(mode="json", exclude_defaults=True)["roles"], "AUDITOR": {"name": "감사", "grade_a": "all"}}}

    def allowed(role, views=None, roles=None):
        ctx = AuthContext(principal_type="user", user_id=ADMIN, status="ACTIVE", role=role, dept_code="FIN", active_pack="it_service", snapshot_at=NOW)
        return view.reads_details(reader(ctx, parse_setting("document_view_permissions", views) if views else DEFAULTS["document_view_permissions"], parse_setting("roles", roles) if roles else DEFAULTS["roles"]))
    assert [allowed(role) for role in ("ADMIN", "COMPANY_ADMIN", "DEPT_MANAGER", "EMPLOYEE")] == [True, True, False, False]
    assert not allowed("EMPLOYEE", every) and not allowed("AUDITOR", None, roles)
    assert allowed("AUDITOR", every | {"rules": [{"who": {"roles": ["AUDITOR"]}, "allowed_depts": "all"}]}, roles)


@pytest.mark.parametrize("path", [LIST, EXPORT])
def test_without_the_details_only_the_way_and_the_request_are_left(path, monkeypatch):
    """감사 담당(사원급): 문서 번호 · 사유 · 앞뒤 값이 없고, 문서 번호나 까닭으로는 찾지 못함(찾아지는지로 있는지 알게 됨). 403 이면 조회 기록도 없음."""
    monkeypatch.setattr(view, "reads_details", lambda who: False)
    secret = row(1, action="doc_acl_update") | {"detail_json": json.dumps({"doc_id": "HR-A-1", "reason": "희망퇴직 명단", "via": "review", "trace_id": "adm-x", "before": {"allowed_depts": ["HR"]}, "job_id": 3, "other_dept": False})}
    odd = row(2) | {"detail_json": json.dumps({"via": {"doc_id": "HR-A-1"}, "trace_id": None})}
    conn, day = FakeConn([secret, odd]), {"from": "2026-12-01", "to": "2026-12-02"}
    res = request(app_with(conn), "GET", path, params=day)
    assert res.status_code == 200 and not [word for word in ("HR-A-1", "희망퇴직", "before", "job_id", "other_dept") if word in res.text]
    if path == LIST:
        assert [item["detail"] for item in res.json()["logs"]] == [{"via": "review", "trace_id": "adm-x", "detail_hidden": True}, {"detail_hidden": True}]
        assert res.json()["logs"][0]["actor"]["name"] == "관리자" and res.json()["logs"][0]["action"] == "doc_acl_update"
    else:
        assert '""detail_hidden"": true' in res.text
    conn = FakeConn([secret])
    for query, field in (({"doc_id": "HR-A-1"}, "doc_id"), ({"doc_id": "NONE"}, "doc_id"), ({"reason": "grade_a_denied"}, "reason")):
        res = request(app_with(conn), "GET", path, params=day | query)
        assert (res.status_code, res.json()["error"]["code"], res.json()["error"]["field"]) == (403, "ROLE_REQUIRED", field)
    assert conn.audits == [] and conn.queries == []


def test_export_csv_bom_columns_formula_and_audit():
    conn = FakeConn([row(2, name="=SUM(A1)"), row(1, actor=None)])
    res = request(app_with(conn), "GET", EXPORT, params={"from": "2026-12-01", "to": "2026-12-02", "doc_id": "IT-FIN-008"})
    assert res.status_code == 200, res.text
    assert res.headers["content-type"] == "text/csv; charset=utf-8"
    assert res.headers["content-disposition"] == 'attachment; filename="audit_2026-12-01_2026-12-02.csv"'
    assert res.headers["cache-control"] == "private, no-store"
    assert res.content.startswith(b"\xef\xbb\xbf")
    lines = res.content.decode("utf-8-sig").splitlines()
    assert lines[0] == "created_at,action,actor_user_id,actor_name,actor_dept,target_user_id,ip_address,detail"
    assert lines[1].startswith(f"2026-12-02T16:20:11+09:00,doc_view,{ADMIN},'=SUM(A1),FIN,,,\"{{\"\"doc_id")
    assert lines[2].startswith("2026-12-02T16:20:11+09:00,doc_view,,,,,,")
    assert json.loads(conn.audits[0][3])["export"] is True and conn.queries[0][1][-1] == LIMITS.audit_export_max_rows + 1


def test_export_row_limit_rolls_back_and_commit_failure_sends_nothing(monkeypatch):
    conn = FakeConn([row(2), row(1)])
    res = request(app_with(conn, export_rows=1), "GET", EXPORT, params={"from": "2026-12-01", "to": "2026-12-02"})
    assert (res.status_code, res.json()["error"]["field"], conn.outcome) == (422, "to", "rollback")
    files = []
    real = view.write_csv

    async def keep(*args):
        files.append(await real(*args))
        return files[-1]

    monkeypatch.setattr(view, "write_csv", keep)
    conn = FakeConn([row(1)], commit_error=asyncpg.SerializationError("synthetic commit failure"))
    res = request(app_with(conn), "GET", EXPORT, params={"from": "2026-12-01", "to": "2026-12-02"})
    assert (res.status_code, res.headers["content-type"]) == (503, "application/json")
    assert "content-disposition" not in res.headers and files[0].closed


def test_redactor_masks_bundle6_and_upload_actions():
    class FakeRedactConn:
        def __init__(self, docs: set[str], concepts: set[str]):
            self.docs, self.concepts = docs, concepts

        async def fetchrow(self, sql, *args):
            if "FROM document d" in sql and args[0] in self.docs:
                return {"doc_id": args[0], "security_level": "B", "allowed_depts": ["FIN"], "doc_type": "POLICY"}
            if "FROM ontology_concept c" in sql and args[0] in self.concepts:
                return {"security_level": "B", "allowed_depts": ["FIN"], "source_doc_type": "POLICY"}
            return None

    ctx = AuthContext(principal_type="user", user_id=ADMIN, status="ACTIVE", role="ADMIN", dept_code="FIN", active_pack="it_service", snapshot_at=NOW)
    who = reader(ctx, DEFAULTS["document_view_permissions"], DEFAULTS["roles"])
    redactor = AuditRedactor(FakeRedactConn({"DOC-OK", "DOC-OK-2"}, {"C-OK"}), who)

    async def run():
        assert (await redactor.redact("doc_upload", {"doc_id": "DOC-OK", "reason": "보임"}))["reason"] == "보임"
        assert (await redactor.redact("doc_upload", {"doc_id": "DOC-SECRET", "reason": "가림"}))["reason"] is None

        pub_ok = {"doc_id": "DOC-OK", "source_doc_ids": ["DOC-OK-2"], "reason": "근거 보임"}
        pub_bad = {"doc_id": "DOC-OK", "source_doc_ids": ["DOC-OK-2", "DOC-SECRET"], "reason": "근거 숨김"}
        assert (await redactor.redact("builder_publish", pub_ok))["reason"] == "근거 보임"
        assert (await redactor.redact("builder_publish", pub_bad))["reason"] is None

        rel_ok = {"doc_id": "DOC-OK", "other_doc_id": "DOC-OK-2", "before": {"clauses": ["제1조"], "priority": "setting"}, "after": {"clauses": ["제2조"], "priority": "document"}, "reason": "충돌"}
        rel_bad = {**rel_ok, "other_doc_id": "DOC-SECRET"}
        assert await redactor.redact("relation_update", rel_ok) == rel_ok
        masked_rel = await redactor.redact("relation_update", rel_bad)
        assert masked_rel["reason"] is None and masked_rel["before"] == {"clauses": None, "priority": "setting"} and masked_rel["after"] == {"clauses": None, "priority": "document"}

        rev_ok = {"doc_id": "DOC-OK", "other_doc_id": "DOC-OK-2", "before": {"status": "approved"}, "after": {"status": "revoked"}, "reason": "거둠"}
        rev_bad = {**rev_ok, "other_doc_id": "DOC-SECRET"}
        assert (await redactor.redact("review_revoke", rev_ok))["reason"] == "거둠"
        masked_rev = await redactor.redact("review_revoke", rev_bad)
        assert masked_rev["reason"] is None and masked_rev["before"] == {"status": "approved"}

        dept = {"dept_code": "FIN", "op": "update", "before": {"focus_concept_ids": ["C-OK", "C-SECRET"]}, "after": {"focus_concept_ids": ["C-SECRET", "C-OK"]}}
        masked_dept = await redactor.redact("dept_update", dept)
        assert masked_dept["before"]["focus_concept_ids"] == ["C-OK"] and masked_dept["after"]["focus_concept_ids"] == ["C-OK"]

    asyncio.run(run())
