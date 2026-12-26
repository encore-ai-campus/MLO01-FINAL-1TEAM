"""Admin feedback review through the REST router and the list-only PostgreSQL role."""
import asyncio
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import asyncpg
from fakes import settings_snapshot
import pytest
from integration_accounts import ISOLATED_LOGIN
from test_api_feedback import HEADER, add_version
from test_api_rate_limits import FIN, HR, KEY, http, isolated_db, role_pool, sample, user

from rag_api import main
from rag_api.feedback import review
from rag_shared.auth_context import get_auth_context
from rag_shared.current_version import KST
from rag_shared.policy_settings import parse_setting
from rag_shared.rate_limits import RateLimiter

LIST = "/admin/v1/feedback"
# KST has entered the next quarter while PostgreSQL retention is still in Q4.
STAMP = datetime(2026, 12, 31, 17, tzinfo=UTC)
GOLDEN_AT = STAMP - timedelta(minutes=17, microseconds=123456)
RESOLUTION_NOTE = "  합성 처리 메모\n다음 줄  "
RETAIN_FROM = datetime(2026, 1, 1, tzinfo=UTC)
RETAIN_TO = datetime(2027, 7, 1, tzinfo=UTC)  # 덤프에 붙은 마지막 정규 파티션(2027 Q2)의 상한, 이 시각부터 DEFAULT

LIST_GRANTS = """
GRANT SELECT (feedback_id, created_at, feedback_type, review_status, dept_code, query_text, comment, cited_chunk_ids,
              cited_version_ids, resolved_by, resolved_at, resolution_note, is_golden_candidate, golden_candidate_at,
              user_id) ON answer_feedback TO rag_app;
GRANT SELECT (user_id, name) ON user_account TO rag_app;
GRANT SELECT (doc_id, title, dept_owner, security_level, knowledge_pack, allowed_depts, current_version_id) ON document TO rag_app;
GRANT SELECT (version_id, doc_id, doc_version, version_status, raw_markdown, effective_to) ON document_version TO rag_app;
"""
PARTITION_ACL = """
SELECT relid::regclass::text AS relation, isleaf,
       has_table_privilege('rag_app', relid, 'SELECT') AS table_select,
       has_any_column_privilege('rag_app', relid, 'SELECT') AS any_select,
       has_column_privilege('rag_app', relid, 'feedback_id', 'SELECT') AS id_select,
       has_column_privilege('rag_app', relid, 'resolution_note', 'SELECT') AS note_select,
       has_column_privilege('rag_app', relid, 'golden_candidate_at', 'SELECT') AS candidate_at_select,
       has_column_privilege('rag_app', relid, 'answer_snapshot', 'SELECT') AS answer_select,
       has_any_column_privilege('rag_app', relid, 'INSERT') AS any_insert
FROM pg_partition_tree('answer_feedback') ORDER BY isleaf, relation
"""


@pytest.fixture(autouse=True)
def review_clock(monkeypatch):
    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz):
            return STAMP.astimezone(tz)

    monkeypatch.setattr(review, "datetime", FixedDateTime)


async def add_feedback(conn, key, chunks=(), versions=(), *, reporter=HR, dept="HR", pack="base",
                       created=STAMP, kind="error_report", status="open", golden=False, resolved=False):
    feedback_id = UUID(int=key)
    await conn.execute("""
        INSERT INTO answer_feedback(feedback_id, user_id, dept_code, knowledge_pack, query_text, answer_snapshot,
            cited_chunk_ids, cited_version_ids, feedback_type, comment, review_status, is_golden_candidate,
            created_at, resolved_by, resolved_at, resolution_note, golden_candidate_at)
        VALUES ($1,$2,$3,$4,'synthetic question','synthetic answer',$5,$6,$7,'synthetic comment',$8,$9,$10,$11,$12,$13,$14)
    """, feedback_id, reporter, dept, pack, chunks, versions, kind, status, golden, created,
        FIN if resolved else None, STAMP if resolved else None, RESOLUTION_NOTE if resolved else None,
        GOLDEN_AT if golden else None)
    return str(feedback_id)


def test_review_scope_acl_snapshot_and_minimum_select(monkeypatch):
    async def run():
        async with isolated_db() as db, role_pool(db, "rag_app") as pool:
            owner = db.owner
            login = list(await pool.fetchrow("SELECT session_user, current_user, current_database(), inet_server_port()"))
            assert login == ["rag_app", "rag_app", db.name, db.root.port]
            received = [dict(row) for row in await owner.fetch(PARTITION_ACL)]
            assert received and all(
                not row["any_select"] and not row["any_insert"]
                for row in received if row["isleaf"])
            await owner.execute("REVOKE ALL ON answer_feedback FROM rag_app")
            await owner.execute(LIST_GRANTS)
            supplemented = [dict(row) for row in await owner.fetch(PARTITION_ACL)]
            parent_rows = [row for row in supplemented if not row["isleaf"]]
            assert parent_rows and all(
                not row["table_select"] and row["any_select"] and row["id_select"]
                and row["note_select"] and row["candidate_at_select"]
                and not row["answer_select"] and not row["any_insert"]
                for row in parent_rows)
            assert all(not row["any_select"] and not row["any_insert"] for row in supplemented if row["isleaf"])
            rejected_sql = {}
            for statement in (
                "SELECT answer_snapshot FROM answer_feedback",
                "SELECT password_hash FROM user_account",
                "SELECT feedback_id FROM answer_feedback_2026_q4",
                "DELETE FROM answer_feedback",
                "DELETE FROM auth_audit_log",
                "SELECT intake_id FROM document_intake",
            ):
                with pytest.raises(asyncpg.InsufficientPrivilegeError) as exc:
                    await pool.fetch(statement)
                assert exc.value.sqlstate == "42501"
                rejected_sql[statement] = exc.value.sqlstate
            assert not await owner.fetchval("SELECT has_table_privilege('rag_app','auth_audit_log','UPDATE')")
            assert not await owner.fetchval("SELECT has_table_privilege('rag_app','auth_audit_log','DELETE')")

            fin = await add_version(owner, "RV-FIN", pack="it_service")
            hr = await add_version(owner, "RV-HR", dept="HR")
            offpack = await add_version(owner, "RV-OFF", pack="ecommerce")
            missing_ptr = await add_version(owner, "RV-NO-CUR", current=False)
            expired = await add_version(owner, "RV-OLD", expired=True)
            old_fin = await add_version(owner, "RV-FIN", version="v0.9", status="archived", current=False, expired=True)
            hr_arch = await add_version(owner, "RV-FIN", version="v0.8", status="archived", current=False,
                                        raw=HEADER.replace("[FIN]", "[HR]"))
            a_arch = await add_version(owner, "RV-FIN", version="v0.7", status="archived", current=False,
                                       raw=HEADER.replace("B", "A").replace("[FIN]", "[HR]"))
            a_doc = await add_version(owner, "RV-A", level="A", dept="HR")
            b_under_a = await add_version(owner, "RV-A", version="v0.9", status="archived", current=False,
                                          raw=HEADER.replace("[FIN]", "[HR]"))
            pending = await add_version(owner, "RV-FIN", version="v0.6", status="pending_review", current=False)
            rejected = await add_version(owner, "RV-FIN", version="v0.5", status="rejected", current=False)
            truncated = await add_version(owner, "RV-FIN", version="v0.4", status="archived", current=False,
                                          raw="---\nallowed_depts: [FIN]\nnotes: " + "x" * 4096 + "\n---\n")
            recursive = await add_version(owner, "RV-FIN", version="v0.3", status="archived", current=False,
                                          raw=HEADER.replace("---\nfixture", "nested: " + "[" * 1750 + "0" + "]" * 1750 + "\n---\nfixture"))
            bad_acl = await add_version(owner, "RV-FIN", version="v0.2", status="archived", current=False,
                                        raw=HEADER.replace("[FIN]", "{broken: ACL}"))
            deleted_doc = await add_version(owner, "RV-GONE")
            malformed = "RV-FIN::v1.0::not-a-chunk"
            wrong_version = "RV-FIN::v9.0::c009"
            in_order = [hr, old_fin, fin, offpack, hr_arch, a_arch, b_under_a, pending, rejected, truncated, recursive,
                        missing_ptr, expired, deleted_doc, bad_acl, old_fin]
            # In this migrated row the version array is sorted independently and deduplicated.
            cited_chunks = [chunk for chunk, _ in in_order] + [malformed, wrong_version]
            cited_versions = sorted({version for _, version in in_order})
            mixed = await add_feedback(owner, 101, cited_chunks, cited_versions, resolved=True, golden=True)
            bad_uuid = await add_feedback(owner, 109, [hr[0]], [fin[1]], dept="FIN")
            hr_only = await add_feedback(owner, 105, [hr[0]], [hr[1]], dept="FIN")
            old_only = await add_feedback(owner, 102, [old_fin[0]], [old_fin[1]])
            off_only = await add_feedback(owner, 103, [offpack[0]], [offpack[1]], pack="ecommerce")
            orphan = await add_feedback(owner, 108, [deleted_doc[0]], [deleted_doc[1]])
            removed_user = UUID(int=599)
            await owner.execute("""
                INSERT INTO user_account(user_id,login_id,name,dept_code,status)
                VALUES($1,$2,'synthetic','FIN','active')
            """, removed_user, ISOLATED_LOGIN["review_deleted"])
            empty = await add_feedback(owner, 107, reporter=removed_user, dept="FIN", pack="ecommerce")
            await owner.execute("DELETE FROM user_account WHERE user_id=$1", removed_user)
            await owner.execute("DELETE FROM chunk_history WHERE chunk_id=$1", old_fin[0])
            await owner.execute("DELETE FROM document WHERE doc_id='RV-GONE'")

            limiter = RateLimiter(pool, KEY, sample())
            await limiter.publish(sample())
            await limiter.consume("search", user(), None)
            counters = await owner.fetchval("SELECT state FROM api_rate.counter")
            audits = await owner.fetchval("SELECT count(*) FROM auth_audit_log")
            ctx = user()
            app = main.create_app()
            app.state.pool, app.state.rate_limiter, app.state.active_pack = pool, limiter, "it_service"
            app.state.split_version = lambda version: {}

            async def auth():
                return ctx

            app.dependency_overrides[get_auth_context] = auth
            async with http(app) as api:
                async def fetch(**params):
                    response = await api.get(LIST, params=params)
                    assert response.status_code == 200, response.text
                    assert response.headers["Cache-Control"] == "private, no-store"
                    body = response.json()
                    assert body["trace_id"].startswith("adm-")
                    return {item["feedback_id"]: item for item in body["feedback"]}, body["next_cursor"]

                manager = ctx
                for changes, code, status in (
                    ({"principal_type": "anonymous"}, "UNAUTHENTICATED", 401),
                    ({"principal_type": "system"}, "UNAUTHENTICATED", 401),
                    ({"status": "PENDING"}, "ACCOUNT_PENDING", 403),
                    ({"status": "REJECTED"}, "ACCOUNT_REJECTED", 403),
                    ({"role": "EMPLOYEE"}, "ROLE_REQUIRED", 403),
                    ({"role": "NEW_HIRE"}, "ROLE_REQUIRED", 403),
                    ({"role": None}, "SERVICE_UNAVAILABLE", 503),
                    ({"user_id": None}, "SERVICE_UNAVAILABLE", 503),
                    ({"dept_code": None}, "SERVICE_UNAVAILABLE", 503),
                    ({"active_pack": "ecommerce"}, "SERVICE_UNAVAILABLE", 503),
                ):
                    ctx = manager.model_copy(update=changes)
                    app.state.pool = None  # admission must terminate before acquiring a connection
                    failure = await api.get(LIST)
                    assert (failure.status_code, failure.json()["error"]["code"]) == (status, code)
                    assert failure.headers["Cache-Control"] == "no-store"
                    app.state.pool = pool
                ctx = manager.model_copy(update={"extra_depts": ["HR"]})
                rows, _ = await fetch()
                assert set(rows) == {mixed, old_only, off_only}  # extra scope affects ACL, not queue selection
                ctx = manager
                first, cursor = await fetch(limit=1)
                assert list(first) == [off_only] and cursor
                rows, _ = await fetch()
                assert set(rows) == {mixed, old_only, off_only}
                shown = rows[mixed]
                assert shown["reporter"] == {"user_id": str(HR), "name": ISOLATED_LOGIN["d1_hr"], "dept_code": "HR"}
                assert shown["resolved_by"] == str(FIN) and shown["resolved_at"].endswith("+09:00")
                assert shown["created_at"].endswith("+09:00")
                assert shown["resolution_note"] == RESOLUTION_NOTE
                assert shown["golden_candidate_at"] == GOLDEN_AT.astimezone(KST).isoformat()
                assert rows[old_only]["resolution_note"] is None and rows[old_only]["golden_candidate_at"] is None
                assert set(shown) == {"feedback_id", "created_at", "feedback_type", "review_status", "reporter",
                                      "question", "comment", "cited", "resolved_by", "resolved_at", "resolution_note",
                                      "is_golden_candidate", "golden_candidate_at"}
                item_schema = app.openapi()["components"]["schemas"]["ReviewListItem"]
                assert {"resolution_note", "golden_candidate_at"} <= set(item_schema["required"])
                assert item_schema["properties"]["resolution_note"]["anyOf"] == [{"type": "string"}, {"type": "null"}]
                assert item_schema["properties"]["golden_candidate_at"]["anyOf"] == [
                    {"type": "string", "format": "date-time"}, {"type": "null"},
                ]
                assert [c["chunk_id"] for c in shown["cited"]] == cited_chunks
                expected = {fin[0]: ("RV-FIN", "feedback synthetic", "FIN"),
                            old_fin[0]: ("RV-FIN", "feedback synthetic", "FIN"),
                            hr[0]: (None, None, "HR"), hr_arch[0]: (None, None, "FIN")}
                for citation in shown["cited"]:
                    assert set(citation) == {"chunk_id", "doc_id", "title", "dept_owner"}
                    assert tuple(citation[k] for k in ("doc_id", "title", "dept_owner")) == expected.get(
                        citation["chunk_id"], (None, None, None)), citation
                ctx = manager.model_copy(update={"role": "ADMIN"})
                all_rows, _ = await fetch()
                assert set(all_rows) == {mixed, bad_uuid, hr_only, old_only, off_only, orphan, empty}
                assert all_rows[empty]["reporter"] == {"user_id": None, "name": None, "dept_code": "FIN"}
                assert all_rows[bad_uuid]["cited"] == [{"chunk_id": hr[0], "doc_id": None, "title": None, "dept_owner": None}]
                assert all_rows[off_only]["cited"][0]["title"] is None
                for chunk_id in (a_arch[0], b_under_a[0], truncated[0], recursive[0], bad_acl[0]):
                    assert next(c for c in all_rows[mixed]["cited"] if c["chunk_id"] == chunk_id) == {
                        "chunk_id": chunk_id, "doc_id": None, "title": None, "dept_owner": None,
                    }
                # 설정으로 EMPLOYEE 를 own_dept 로 열면 역할 이름과 상관없이 자기 부서 신고만(P1-1)
                app.state.settings_snapshot = settings_snapshot(departments={}, admin_features=parse_setting(
                    "admin_features", {"feedback_review": {"roles": {"EMPLOYEE": {"scope": "own_dept"}}}}))
                ctx = manager.model_copy(update={"role": "EMPLOYEE"})
                employee_rows, _ = await fetch()
                assert set(employee_rows) == {mixed, old_only, off_only}
                del app.state.settings_snapshot
                ctx = manager
                real_fetch = asyncpg.pool.PoolConnectionProxy.fetch
                snapshots = []

                async def transfer_after_page(conn, sql, *args, **kwargs):
                    selected = await real_fetch(conn, sql, *args, **kwargs)
                    if not snapshots and "AS reporter_name" in sql:
                        snapshots.append((await conn.fetchval("SHOW transaction_isolation"),
                                          await conn.fetchval("SHOW transaction_read_only")))
                        await owner.execute("UPDATE document SET dept_owner='HR',title='new owner' WHERE doc_id='RV-FIN'")
                    return selected

                monkeypatch.setattr(asyncpg.pool.PoolConnectionProxy, "fetch", transfer_after_page)
                old_snapshot, _ = await fetch()
                assert snapshots == [("repeatable read", "on")]
                assert old_snapshot[mixed]["cited"][1]["title"] == "feedback synthetic"
                assert old_snapshot[mixed]["cited"][1]["dept_owner"] == "FIN"
                following, next_page = await fetch(cursor=cursor, limit=1)
                assert list(following) == [mixed] and next_page is None  # old_only moved to HR; mixed has other FIN evidence
                ctx = user(HR, dept="HR")
                new_owner, _ = await fetch()
                assert {mixed, old_only} <= new_owner.keys() and bad_uuid not in new_owner
                assert new_owner[old_only]["cited"] == [
                    {"chunk_id": old_fin[0], "doc_id": None, "title": None, "dept_owner": "HR"},
                ]

            assert await owner.fetchval("SELECT state FROM api_rate.counter") == counters
            assert await owner.fetchval("SELECT count(*) FROM auth_audit_log") == audits
            if path := os.environ.get("RAG_REVIEW_LIST_DB_OUT"):
                Path(path).write_text(json.dumps({"login": login, "received_partition_acl": received,
                                                 "supplemented_partition_acl": supplemented, "rejections": rejected_sql,
                                                 "column_grants": LIST_GRANTS.strip(), "snapshot": snapshots,
                                                 "nullable_list_fields": ["resolution_note", "golden_candidate_at"],
                                                 "audit_delta": 0, "counter_delta": 0}, indent=2) + "\n")

    asyncio.run(run())


def test_review_utc_period_compound_keyset_and_filters():
    async def run():
        async with isolated_db() as db, role_pool(db, "rag_app") as pool:
            await db.owner.execute(LIST_GRANTS)
            # 보이는 범위 = 실제 PG 보관(정책 설정화 계획 1.4): 운영처럼 2026 Q1 ~ Q3 정규 파티션을 붙여 4분기를 보관
            for quarter, (lo, hi) in enumerate((("01", "04"), ("04", "07"), ("07", "10")), start=1):
                await db.owner.execute(f"CREATE TABLE answer_feedback_2026_q{quarter} PARTITION OF answer_feedback"
                                       f" FOR VALUES FROM ('2026-{lo}-01 00:00+00') TO ('2026-{hi}-01 00:00+00')")
            bottom = await add_feedback(db.owner, 210, created=RETAIN_FROM)
            a = await add_feedback(db.owner, 211)
            b = await add_feedback(db.owner, 212, kind="revision_request", status="in_review", golden=True)
            c = await add_feedback(db.owner, 213, golden=True)
            # The same UUID can occur in another partition; the cursor still needs both columns.
            previous_same_id = await add_feedback(db.owner, 213, created=STAMP - timedelta(days=100))
            like = await add_feedback(db.owner, 214, kind="like", golden=True)
            resolved = await add_feedback(db.owner, 215, status="resolved", golden=True)
            dismissed = await add_feedback(db.owner, 216, status="dismissed", kind="revision_request")
            before_window = await add_feedback(db.owner, 217, created=RETAIN_FROM - timedelta(microseconds=1))
            assert await db.owner.fetchval("SELECT tableoid::regclass::text FROM answer_feedback WHERE feedback_id=$1",
                                           UUID(before_window)) == "answer_feedback_default"
            await add_feedback(db.owner, 218, created=RETAIN_TO)

            app = main.create_app()
            app.state.pool, app.state.active_pack = pool, "it_service"
            app.state.split_version = lambda version: {}

            async def auth():
                return user(role="ADMIN")

            app.dependency_overrides[get_auth_context] = auth
            async with http(app) as api:
                async def get(**params):
                    response = await api.get(LIST, params=params)
                    assert response.status_code == 200, response.text
                    result = response.json()
                    return [r["feedback_id"] for r in result["feedback"]], result["next_cursor"]

                expected = [c, b, a, previous_same_id, bottom]
                assert (await get())[0] == expected
                for direction, order in (("oldest", list(reversed(expected))), ("newest", expected)):
                    ids, cursor = [], None
                    for _ in range(len(order)):
                        options = {"sort": direction, "limit": "1"}
                        if cursor:
                            options["cursor"] = cursor
                        page, cursor = await get(**options)
                        ids.extend(page)
                    assert ids == order and cursor is None

                assert (await get(golden="true"))[0] == [like, c, b]
                assert (await get(golden="false"))[0] == expected
                assert (await get(golden="true", status="resolved, in_review", type="revision_request"))[0] == [b]
                assert (await get(golden="true", status="resolved,in_review,resolved", type="revision_request,revision_request"))[0] == [b]
                assert (await get(golden="true", status="resolved"))[0] == [resolved]
                assert (await get(type="like"))[0] == [like]
                assert (await get(status="dismissed"))[0] == [dismissed]
                _, cursor = await get(limit="1")
                direction, stamp, identifier = cursor.split("|")
                assert "Z" not in stamp and "+" not in stamp
                old_utc = datetime.fromisoformat(stamp).replace(tzinfo=KST).astimezone(UTC).isoformat(timespec="microseconds")
                old_cursor = f"{direction}|{old_utc.replace('+00:00', 'Z')}|{identifier}"  # 바꾸기 전 UTC 커서, 같은 시각

                for invalid in (
                    {"cursor": ""}, {"cursor": "x"}, {"cursor": cursor, "sort": "oldest"}, {"cursor": old_cursor},
                    {"cursor": "newest|2026-02-31T00:00:00.000000|" + a}, {"cursor": cursor[:-1] + "z"},
                    {"cursor": "newest|0001-01-01T08:59:59.999999|" + a},
                    {"status": "open,"}, {"status": "other"}, {"status": ""}, {"type": "like,,error_report"},
                    {"type": ""}, {"type": "unknown"}, {"sort": "desc"}, {"golden": "yes"}, {"limit": "0"},
                    {"limit": "201"}, {"limit": "1.5"},
                ):
                    response = await api.get(LIST, params=invalid)
                    assert (response.status_code, response.json()["error"]["code"]) == (422, "VALIDATION_FAILED")

    asyncio.run(run())
