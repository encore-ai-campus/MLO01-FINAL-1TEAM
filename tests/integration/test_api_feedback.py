"""Feedback intake through the REST router, using PostgreSQL v2.3 service logins."""
import asyncio
import json
import os
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import UUID

import asyncpg
import pytest
import yaml
from fakes import settings_snapshot
from integration_accounts import feedback_fixture_login
from test_api_rate_limits import KEY, NOW, app_state, assert_429, http, isolated_db, role_pool, user

from rag_api import main
from rag_api.feedback import service
from rag_shared.auth_context import get_auth_context
from rag_shared.cleanse import cleanse, mask_pii
from rag_shared.policy_settings import parse_setting
from rag_shared.rate_settings import DEFAULT_PATH, RateSettings
from rag_shared.rate_limits import RateLimiter

FEEDBACK = "/api/v1/feedback"
HEADER = "---\nsecurity_level: B\nallowed_depts: [FIN]\n---\nfixture archived body"
# Parent grants are the ones needed by an INSERT routed to a partition.
FEEDBACK_GRANTS = """
GRANT INSERT ON answer_feedback TO rag_app;
GRANT SELECT (feedback_id) ON answer_feedback TO rag_app;
"""
PRIVILEGES = """
SELECT has_table_privilege('rag_app','answer_feedback','INSERT') AS insert_parent,
       has_column_privilege('rag_app','answer_feedback','feedback_id','SELECT') AS select_id,
       has_column_privilege('rag_app','answer_feedback','query_text','SELECT') AS select_text,
       has_any_column_privilege('rag_app','auth_audit_log','INSERT') AS insert_audit
"""


async def add_version(conn, doc_id, *, version="v1.0", status="active", pack="base",
                      level="B", dept="FIN", raw=HEADER, current=True, expired=False):
    await conn.execute("""
        INSERT INTO document(doc_id,title,doc_type,source_tier,knowledge_pack,dept_owner,security_level,allowed_depts)
        VALUES($1,'feedback synthetic','official_policy',1,$2,$3::varchar,$4,ARRAY[$3::varchar]::text[]) ON CONFLICT DO NOTHING
    """, doc_id, pack, dept, level)
    version_id = await conn.fetchval("""
        INSERT INTO document_version(doc_id,doc_version,version_status,raw_markdown,content_hash,effective_from,effective_to)
        VALUES($1,$2,$3,$4,repeat('0',64),'2020-01-01',CASE WHEN $5 THEN DATE '2020-12-31' END)
        RETURNING version_id
    """, doc_id, version, status, raw, expired)
    if current:
        await conn.execute("UPDATE document SET current_version_id=$2 WHERE doc_id=$1", doc_id, version_id)
    chunk_id = f"{doc_id}::{version}::c001"
    chunk_table = "chunk" if current else "chunk_history"
    await conn.execute(f"""
        INSERT INTO {chunk_table}(chunk_id,doc_id,version_id,chunk_index,section_path,content,tsv,embedding)
        VALUES($1,$2,$3,1,'fixture','synthetic evidence',to_tsvector('simple','synthetic evidence'),$4::halfvec)
    """, chunk_id, doc_id, version_id, str([1.] + [0.] * 1023))
    return chunk_id, version_id


def test_feedback_intake_stores_onlyreadable_citations_and_redacts(caplog):
    async def run():
        async with isolated_db() as db, role_pool(db, "rag_app") as pool:
            owner = db.owner
            original = dict(await owner.fetchrow(PRIVILEGES))
            assert not await owner.fetchval("SELECT has_table_privilege('rag_app','answer_feedback','DELETE')")
            assert not await owner.fetchval("SELECT has_column_privilege('rag_app','user_account','password_hash','SELECT')")
            await owner.execute("REVOKE ALL ON answer_feedback FROM rag_app")
            await owner.execute("GRANT SELECT ON document, document_version, chunk, chunk_history TO rag_app")
            await owner.execute(FEEDBACK_GRANTS)
            supplemented = dict(await owner.fetchrow(PRIVILEGES))
            assert supplemented["insert_parent"] and supplemented["select_id"]
            assert not supplemented["select_text"]
            assert not await owner.fetchval("SELECT has_column_privilege('rag_app','answer_feedback','answer_snapshot','SELECT')")
            roles = dict(await pool.fetchrow("SELECT session_user, current_user, current_database(), inet_server_port()"))
            assert tuple(roles.values()) == ("rag_app", "rag_app", db.name, db.root.port)

            current = await add_version(owner, "F-CUR", pack="it_service")
            prior = await add_version(owner, "F-CUR", version="v0.9", status="archived", current=False, expired=True)
            base = await add_version(owner, "F-BASE")
            outside = [
                await add_version(owner, "F-INACTIVE", pack="ecommerce"),
                await add_version(owner, "F-BENCHMARK", pack="benchmark"),
                await add_version(owner, "F-A", level="A", dept="HR"),
                await add_version(owner, "F-B", level="B", dept="HR"),
                await add_version(owner, "F-NO-PTR", current=False),
                await add_version(owner, "F-EXPIRED", expired=True),
                await add_version(owner, "F-CUR", version="v0.1", status="pending_review", current=False),
                await add_version(owner, "F-CUR", version="v0.2", status="rejected", current=False),
                await add_version(owner, "F-CUR", version="v0.3", status="archived", raw="body only", current=False),
                await add_version(owner, "F-CUR", version="v0.4", status="archived",
                                  raw="---\nallowed_depts: [FIN]\nnotes: " + "x" * 4096 + "\n---\n", current=False),
                await add_version(owner, "F-CUR", version="v0.5", status="archived", current=False,
                                  raw=HEADER.replace("[FIN]", "[HR]")),
                await add_version(owner, "F-CUR", version="v0.6", status="archived", current=False,
                                  raw=HEADER.replace("level: B", "level: A").replace("[FIN]", "[HR]")),
            ]
            nested = "nested: " + "[" * 1750 + "0" + "]" * 1750
            malformed, _ = await add_version(owner, "F-CUR", version="v0.7", status="archived", current=False,
                                             raw=HEADER.replace("---\nfixture", nested + "\n---\nfixture"))
            # A syntactically correct ID with mismatched chunk doc, doc ID, or version tag.
            await owner.execute("""
                INSERT INTO chunk(chunk_id,doc_id,version_id,chunk_index,section_path,content,tsv,embedding)
                SELECT copy.chunk_id, copy.doc_id, $1, copy.n, section_path, content, tsv, embedding FROM chunk
                CROSS JOIN (VALUES('F-CUR::v1.0::c002','F-BASE',2), ('F-OTHER::v1.0::c003','F-CUR',3),
                                  ('F-CUR::v9.9::c004','F-CUR',4)) copy(chunk_id,doc_id,n)
                WHERE chunk.chunk_id=$2
            """, current[1], current[0])
            denied = [c[0] for c in outside] + ["F-MISSING::v1.0::c001", "F-CUR::v1.0::c002",
                                                 "F-OTHER::v1.0::c003", "F-CUR::v9.9::c004"]
            versions = {"F-CUR::v1.0::c002": current[1]}  # 읽을 수 있는 판이면 조각이 없어도 남음
            kept = [chunk_id if chunk_id in versions else None for chunk_id in denied]  # 못 읽는 것과 없는 것이 똑같이 NULL
            ctx = user()
            app = main.create_app()
            app.state.pool = pool
            app.state.active_pack = "it_service"
            app.state.settings_snapshot = settings_snapshot(input_pii_policy=parse_setting("input_pii_policy", {"feedback": "protect"}))

            async def auth():
                return ctx

            app.dependency_overrides[get_auth_context] = auth
            audit_before = await owner.fetchval("SELECT count(*) FROM auth_audit_log")
            before = await owner.fetchval("SELECT count(*) FROM answer_feedback")
            async with http(app) as client:
                async def send(status, **changes):
                    response = await client.post(FEEDBACK, json={"feedback_type": "error_report", "question": "합성 질문", **changes})
                    assert response.status_code == status, response.text
                    return response.json()

                original_ctx = ctx
                for change, status, code in (
                    ({"principal_type": "anonymous"}, 401, "UNAUTHENTICATED"),
                    ({"principal_type": "system", "user_id": None}, 401, "UNAUTHENTICATED"),
                    ({"status": "PENDING"}, 403, "ACCOUNT_PENDING"),
                    ({"status": "REVISION_REQ"}, 403, "ACCOUNT_PENDING"),
                    ({"status": "REJECTED"}, 403, "ACCOUNT_REJECTED"),
                    ({"status": None}, 503, "SERVICE_UNAVAILABLE"),
                    ({"user_id": None}, 503, "SERVICE_UNAVAILABLE"),
                    ({"role": None}, 503, "SERVICE_UNAVAILABLE"),
                    ({"active_pack": None}, 503, "SERVICE_UNAVAILABLE"),
                ):
                    ctx = original_ctx.model_copy(update=change)
                    assert (await send(status, question=""))["error"]["code"] == code
                ctx = original_ctx
                for fields in (
                    {"feedback_type": "other"}, {"feedback_type": "like", "comment": ""},
                    {"question": " \u3000 "}, {"question": "x" * 501}, {"answer": "x" * 8001},
                    {"comment": "x" * 1001}, {"cited_chunk_ids": denied * 2}, {"cited_chunk_ids": ["bad"]},
                    {"cited_chunk_ids": ["X::v1.0::c" + "0" * 119]}, {"cited_chunk_ids": ["X\0::v1.0::c001"]},
                    {"question": "x\0x"}, {"answer": "x\0x"}, {"comment": "x\0x"},
                ):
                    assert (await send(422, **fields))["error"]["code"] == "VALIDATION_FAILED"

                for field, value, kind in (
                    ("question", "합성 <!-- 주민 900101-1234567 -->", "resident_registration_number"),
                    ("answer", "카드 4111<!--숨김-->-1111-1111-1111", "card_number"),
                    ("comment", "여권 M12345678", "passport_number"),
                    ("comment", "계좌 <!--110-123-456789-->", "account_number"),
                    ("comment", "<!--연락 ０１０－１２３４－５６７８, 주민 ９００１０１－１２３４５６７-->", "resident_registration_number"),
                ):
                    error = (await send(400, **{field: value}))["error"]
                    assert set(error) == {"code", "message", "trace_id", "field", "issues"}
                    assert (error["code"], error["field"], error["issues"]) == (
                        "VALIDATION_FAILED", field, ["DATA:PII_IN_REASON:" + kind])
                    assert value not in str(error)
                assert await owner.fetchval("SELECT count(*) FROM answer_feedback") == before

                accepted = await send(
                    201, question="  가　질문 <!--무해-->\u200b  ", answer="앞  \t\n\n\n\n<!-- 메모 -->\n연락 010<!--끼움-->-1234-5678\n뒤",
                    comment="<!--연락 010-1234-5678-->\n| 김합성 과장 급여 | 3,500<!--분할-->,000원 |\n연락 <!--010-0123-4567",
                    cited_chunk_ids=[prior[0], *denied, current[0], base[0], prior[0]])
                assert set(accepted) == {"feedback_id", "trace_id", "warnings"}
                assert accepted["warnings"] == ["WARN:PII_IN_REASON"]
                stored = dict(await owner.fetchrow("SELECT * FROM answer_feedback WHERE feedback_id=$1", UUID(accepted["feedback_id"])))
                assert [stored[k] for k in ("user_id", "dept_code", "knowledge_pack", "feedback_type", "review_status")] == [
                    ctx.user_id, "FIN", "it_service", "error_report", "open"]
                assert (stored["query_text"], stored["answer_snapshot"], stored["comment"]) == (
                    "가　질문 <!--무해-->\u200b", "앞  \t\n\n\n\n<!-- 메모 -->\n연락 ●●●●●--●●--●-●●●●-●●●●\n뒤",
                    "<!--연락 ●●●-●●●●-●●●●-->\n| 김합성 과장 급여 | ●●●●●●●--●●--●●●●●● |\n연락 <!--●●●-●●●●-●●●●")
                for value in (stored["query_text"], stored["answer_snapshot"], stored["comment"]):
                    assert not any(mask_pii(value)[1].values()) and not any(mask_pii(cleanse(value))[1].values())
                assert stored["cited_chunk_ids"] == [prior[0], *kept, current[0], base[0], prior[0]]
                assert stored["cited_version_ids"] == [prior[1], *(versions.get(chunk_id) for chunk_id in denied), current[1], base[1], prior[1]]

                mixed = await send(201, cited_chunk_ids=[current[0], malformed, prior[0]])
                row = await owner.fetchrow("SELECT cited_chunk_ids,cited_version_ids FROM answer_feedback WHERE feedback_id=$1",
                                           UUID(mixed["feedback_id"]))
                assert row["cited_chunk_ids"] == [current[0], None, prior[0]]
                assert row["cited_version_ids"] == [current[1], None, prior[1]]

                for i, (role, kind) in enumerate((("ADMIN", "like"), ("DEPT_MANAGER", "like"),
                                                   ("EMPLOYEE", "revision_request"), ("NEW_HIRE", "like")), start=590):
                    uid = UUID(int=i)
                    await owner.execute("""
                        INSERT INTO user_account(user_id,login_id,name,dept_code,role,status)
                        VALUES($1,$2,'synthetic','FIN',$3,'active')
                    """, uid, feedback_fixture_login(i), role.lower())
                    ctx = original_ctx.model_copy(update={"role": role, "user_id": uid})
                    candidates = [outside[j][0] for j in (2, 3, -1)] if role == "ADMIN" else []
                    reply = await send(201, feedback_type=kind, question="x" * 500, answer="x" * 8000,
                                       cited_chunk_ids=candidates)
                    assert reply["warnings"] == []
                    row = await owner.fetchrow("SELECT user_id,cited_chunk_ids FROM answer_feedback WHERE feedback_id=$1",
                                               UUID(reply["feedback_id"]))
                    assert row["user_id"] == uid
                    assert row["cited_chunk_ids"] == ([None, outside[3][0], None] if role == "ADMIN" else [])
                ctx = original_ctx
                # 볼 수 없는 문서와 없는 문서를 인용한 신고의 답은 같음: 있는지 알리지 않음
                first = await send(201, comment="x" * 1000, cited_chunk_ids=[denied[0]] * 20)
                second = await send(201, comment="x" * 1000, cited_chunk_ids=[denied[-1]] * 20)
                assert first["feedback_id"] != second["feedback_id"] and first["warnings"] == second["warnings"] == []
                assert first.keys() == second.keys()

                before_failure = await owner.fetchval("SELECT count(*) FROM answer_feedback")
                await owner.execute("REVOKE SELECT ON answer_feedback FROM rag_app")
                revoked = dict(await owner.fetchrow(PRIVILEGES))
                assert not revoked["select_id"] and revoked["insert_parent"]
                with pytest.raises(asyncpg.InsufficientPrivilegeError) as denied_insert:
                    await pool.fetchval(service.INSERT_SQL, ctx.user_id, "FIN", "it_service", "synthetic", None, None, "like", [], [])
                assert denied_insert.value.sqlstate == "42501"
                rejected = await send(500, question="synthetic-failure-marker")
                assert rejected["error"]["code"] == "INTERNAL_ERROR" and "synthetic-failure-marker" not in str(rejected)
                assert any(getattr(r, "code", None) == "42501" and getattr(r, "trace_id", None) == rejected["error"]["trace_id"]
                           for r in caplog.records)

                # A deferred constraint failure makes INSERT succeed inside the transaction and fail at commit.
                await owner.execute("""
                    GRANT SELECT (feedback_id) ON answer_feedback TO rag_app;
                    CREATE FUNCTION fixture_feedback_commit() RETURNS trigger LANGUAGE plpgsql AS $$
                    BEGIN RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='fixture commit failure'; END $$;
                    CREATE CONSTRAINT TRIGGER feedback_commit AFTER INSERT ON answer_feedback
                    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION fixture_feedback_commit();
                """)
                commit = await send(500)
                assert commit["error"]["code"] == "INTERNAL_ERROR"
                assert any(getattr(r, "code", None) == "23514" and getattr(r, "trace_id", None) == commit["error"]["trace_id"]
                           for r in caplog.records)
                assert await owner.fetchval("SELECT count(*) FROM answer_feedback") == before_failure
                assert await owner.fetchval("SELECT count(*) FROM auth_audit_log") == audit_before
                if path := os.environ.get("RAG_FEEDBACK_DB_OUT"):
                    Path(path).write_text(json.dumps({"session": roles, "received_feedback_acl": original,
                                                     "test_feedback_acl": supplemented, "revoked": revoked,
                                                     "returning_sqlstate": denied_insert.value.sqlstate,
                                                     "commit_sqlstate": "23514", "failed_insert_and_commit_rows": 0,
                                                     "audit_rows": 0}, indent=2) + "\n")
    asyncio.run(run())


def test_feedback_quota_does_not_charge_invalid_requests_or_other_features(monkeypatch, caplog):
    now = NOW
    fetchval = asyncpg.pool.PoolConnectionProxy.fetchval

    async def fixed_time(conn, sql, *args, **kwargs):
        if sql == "SELECT clock_timestamp()":
            return now
        return await fetchval(conn, sql, *args, **kwargs)

    monkeypatch.setattr(asyncpg.pool.PoolConnectionProxy, "fetchval", fixed_time)

    async def run():
        nonlocal now
        async with isolated_db() as db, role_pool(db, "rag_app") as pool, role_pool(db, "rag_pipeline") as pipeline:
            await db.owner.execute(FEEDBACK_GRANTS)
            data = yaml.safe_load(DEFAULT_PATH.read_text())
            data["rate"]["enabled"] = True
            settings = RateSettings.model_validate(data)
            writer, reader = RateLimiter(pool, KEY, settings), RateLimiter(pipeline, KEY, settings)
            await writer.publish(settings)
            assert (await reader.verify()).limits["employee"]["feedback"].model_dump() == {"minute": 10, "day": 50}
            api = app_state(main.create_app(), writer)
            api.state.pool = pool
            api.state.settings_snapshot = settings_snapshot(input_pii_policy=parse_setting("input_pii_policy", {"feedback": "protect"}))
            await writer.consume("search", user(), None)

            async def usage():
                return json.loads(await db.owner.fetchval("SELECT state FROM api_rate.counter"))["usage"]

            offpack, _ = await add_version(db.owner, "F-MISMATCH", pack="ecommerce")
            citations = AsyncMock(wraps=service.readable)
            monkeypatch.setattr(service, "readable", citations)
            normal_auth = api.dependency_overrides[get_auth_context]

            async def wrong_pack():
                return user().model_copy(update={"active_pack": "ecommerce"})

            async with http(api) as client:
                body = {"feedback_type": "like", "question": "합성"}
                api.dependency_overrides[get_auth_context] = wrong_pack
                before = await usage()
                mismatch = await client.post(FEEDBACK, json=body | {"cited_chunk_ids": [offpack]})
                assert (mismatch.status_code, mismatch.json()["error"]["code"]) == (503, "SERVICE_UNAVAILABLE")
                citations.assert_not_awaited()
                assert await usage() == before
                assert not await db.owner.fetchval("SELECT count(*) FROM answer_feedback")
                api.dependency_overrides[get_auth_context] = normal_auth
                assert (await client.post(FEEDBACK, json={})).status_code == 422
                assert "feedback" not in await usage()
                assert (await client.post(FEEDBACK, json=body | {"question": "합성 카드 4111-1111-1111-1111"})).status_code == 400
                await db.owner.execute("REVOKE SELECT ON answer_feedback FROM rag_app")
                assert (await client.post(FEEDBACK, json=body)).status_code == 500
                await db.owner.execute("GRANT SELECT (feedback_id) ON answer_feedback TO rag_app")
                for _ in range(8):
                    assert (await client.post(FEEDBACK, json=body)).status_code == 201
                minute = await client.post(FEEDBACK, json=body)
                assert_429(minute)
                assert minute.headers["Retry-After"] == "60"
                for _ in range(4):
                    now += timedelta(minutes=1)
                    for _ in range(10):
                        assert (await client.post(FEEDBACK, json=body)).status_code == 201
                daily = await client.post(FEEDBACK, json=body)
                assert_429(daily)
                assert int(daily.headers["Retry-After"]) > 3600
                assert (await usage())["feedback"]["day"][1] == 50 and (await usage())["search"]["day"][1] == 1
                assert await db.owner.fetchval("SELECT count(*) FROM answer_feedback") == 48
                assert any(getattr(r, "api_path", None) == FEEDBACK and getattr(r, "code", None) == "RATE_LIMITED"
                           for r in caplog.records)
                data["rate"]["features"]["feedback"] = False
                await writer.publish(RateSettings.model_validate(data | {"version": settings.version + 1}))
                assert (await client.post(FEEDBACK, json=body)).status_code == 201
                assert (await usage())["feedback"]["day"][1] == 50
                if path := os.environ.get("RAG_FEEDBACK_LIMIT_OUT"):
                    Path(path).write_text(json.dumps({"retry_after": {"minute": 60, "day": int(daily.headers["Retry-After"])},
                                                     "counts": await usage(), "pre_disable_stored_rows": 48}, indent=2) + "\n")

    asyncio.run(run())
