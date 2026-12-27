"""핵심 보호 묶음과 DB: 옮겨 적은 SQL 이 파이썬 판정과 같은 문서를 고르는지, DB 트리거 · CHECK 와 뜻이 같은지."""
import asyncio
import itertools
import uuid
from datetime import UTC, date, datetime

import asyncpg
from test_api_documents_admin import ADMIN_UID, DOCS, _ctx, _insert_doc, _insert_ver, _make_app, _seed_users
from test_api_documents_restore import _apply_pr6_increments, _full_header
from test_api_rate_limits import http, isolated_db, role_pool

from readers import default_reader
from rag_api.auth.context import get_auth_context
from rag_api.audit import later
from rag_api.knowledge_engine.acl import access_filter
from rag_api.knowledge_engine.pg_backend import DocumentStore, PgGraphStore
from rag_pipeline.age_maintenance import _active_assertions
from rag_shared.auth_context import AuthContext
from rag_shared.policy.document_view import can_view, not_view_sql, view_sql
from rag_shared.policy.protection import Gate, can_be_discoverable, is_open_to, withheld
from rag_shared.policy.protection_sql import derivable_sql, open_to_sql
from rag_shared.sql import render
from old_workflow_policy import DEFAULT_WORKFLOW_POLICY, read_old

ACCESS = {"PRT-A": ("A", ["HR"]), "PRT-A2": ("A", ["LGL", "OPS"]), "PRT-B": ("B", ["HR"]), "PRT-C": ("C", ["ALL_EMP"]), "PRT-D": ("D", ["PUBLIC"])}


def _person(role, dept, extra) -> AuthContext:
    return AuthContext(principal_type="user", status="ACTIVE", role=role, dept_code=dept, extra_depts=extra, active_pack="it_service",
                       snapshot_at=datetime(2026, 12, 26, tzinfo=UTC))


async def _seed(conn):
    for doc_id, (level, depts) in ACCESS.items():
        await _insert_doc(conn, doc_id, doc_id, dept="HR", level=level, allowed=depts)
        await _insert_ver(conn, doc_id, "v1.0", "active", current=True)


async def _picked(conn, where) -> set[str]:
    sql, args = render("SELECT d.doc_id FROM document d WHERE d.doc_id LIKE 'PRT-%' AND ({where})", where=where)
    return {r["doc_id"] for r in await conn.fetch(sql, *args)}


def test_sql_picks_the_documents_the_python_decision_lets_through():
    async def run():
        async with isolated_db() as db:
            await _seed(db.owner)
            for role, (dept, extra) in itertools.product(("ADMIN", "DEPT_MANAGER", "EMPLOYEE"), (("HR", []), ("FIN", ["OPS"]), ("FIN", []), (None, []))):
                ctx = _person(role, dept, extra)
                for v in (default_reader(ctx).view, default_reader(ctx).view.any_dept()):
                    inside = {doc_id for doc_id, (level, depts) in ACCESS.items() if can_view(v, {"security_level": level, "allowed_depts": depts, "doc_type": "official_policy"})}
                    assert await _picked(db.owner, view_sql(v)) == inside
                    assert await _picked(db.owner, not_view_sql(v)) == ACCESS.keys() - inside
            assert await _picked(db.owner, derivable_sql()) == {doc_id for doc_id, (level, _) in ACCESS.items() if not withheld(level)}
            for dept in ("HR", "OPS", "FIN"):
                assert await _picked(db.owner, open_to_sql(dept)) == {doc_id for doc_id, (_, depts) in ACCESS.items() if is_open_to(depts, dept)}
    asyncio.run(run())


async def _refused(conn, sql, *args) -> bool:
    try:
        async with conn.transaction():
            await conn.execute(sql, *args)
    except (asyncpg.RaiseError, asyncpg.CheckViolationError):
        return True
    return False


def test_database_guards_agree_with_the_default_bundle():
    """DB 는 등급을 글로 적어 둠(증분은 DBA 몫). 묶음의 보호 등급이나 존재 공개 등급을 바꾸면 여기서 어긋남."""
    async def run():
        async with isolated_db() as db:
            conn = db.owner
            await _seed(conn)
            for n, (doc_id, (level, depts)) in enumerate(ACCESS.items()):
                own = (level, depts) if not withheld(level) else ("B", depts)  # 용어 · 엣지 표의 등급은 B · C · D 뿐
                assert await _refused(conn, "INSERT INTO ontology_concept (concept_id, canonical_term, description, knowledge_pack, source_doc_id, security_level,"
                                      " allowed_depts, status, is_active) VALUES ($1, $1, 'd', 'base', $2, $3, $4, 'approved', TRUE)",
                                      f"PRT-T{n}", doc_id, *own) is withheld(level), doc_id
                assert await _refused(conn, "INSERT INTO knowledge_assertion (relation_type, subject_key, subject_name, object_key, object_name, source_doc_id,"
                                      " security_level, allowed_depts, status) VALUES ('precedes', $1, $1, 'X', 'X', $1, $2, $3, 'approved')",
                                      doc_id, *own) is withheld(level), doc_id
                shown_refused = await _refused(conn, "UPDATE document SET is_discoverable = TRUE WHERE doc_id = $1", doc_id)
                assert shown_refused is withheld(level) and not (shown_refused and can_be_discoverable(level)), doc_id
            live = "SELECT (SELECT is_active FROM ontology_concept WHERE source_doc_id = $1), (SELECT is_active FROM knowledge_assertion WHERE source_doc_id = $1)"
            assert tuple(await conn.fetchrow(live, "PRT-B")) == (True, True)
            await conn.execute("UPDATE document SET security_level = 'A', is_discoverable = FALSE WHERE doc_id = 'PRT-B'")
            assert tuple(await conn.fetchrow(live, "PRT-B")) == (False, False)  # 보호 등급이 되면 용어 · 엣지가 꺼짐
    asyncio.run(run())


def test_edges_from_a_grade_a_document_are_left_out_even_when_the_database_kept_them_on():
    """보통은 트리거가 먼저 끔. 트리거가 놓친 켜진 엣지도 읽기 · AGE 다시 만들기의 조건이 뺌: 허용 부서 안의 사람에게도."""
    async def run():
        async with isolated_db() as db, role_pool(db, "rag_app") as pool:
            await _seed(db.owner)
            edge = await db.owner.fetchval(
                "INSERT INTO knowledge_assertion (relation_type, subject_key, subject_name, object_key, object_name, source_doc_id, security_level, allowed_depts,"
                " status) VALUES ('precedes', 'PRT-B', 'PRT-B', 'PRT-C', 'PRT-C', 'PRT-B', 'B', '{HR}', 'approved') RETURNING assertion_id")
            today, flt = date(2026, 12, 26), access_filter(default_reader(_person("EMPLOYEE", "HR", [])), ["base", "it_service"], date(2026, 12, 26), gate=Gate.READ)
            graph, store = PgGraphStore(pool), DocumentStore(pool)

            async def seen():
                out = await graph.step_edges(flt, ["PRT-B"], relation_type="precedes", direction="out", limit=5)
                back = await graph.step_edges(flt, ["PRT-C"], relation_type="precedes", direction="in", limit=5)
                return [bool(found) for found in (out, back, await store.verify_assertions(flt, [edge]), await _active_assertions(db.owner, today))]
            assert await seen() == [True] * 4
            await db.owner.execute("ALTER TABLE document DISABLE TRIGGER trg_document_sync_semantics")
            await db.owner.execute("UPDATE document SET security_level = 'A' WHERE doc_id = 'PRT-B'")
            assert await db.owner.fetchval("SELECT is_active FROM knowledge_assertion WHERE assertion_id = $1", edge)
            assert await seen() == [False] * 4
    asyncio.run(run())


def test_a_designated_reviewer_sees_no_record_of_a_document_closed_to_the_department():
    """ⓒ 문서 상세 · 복원 작업: 다른 부서 문서를 검수하도록 지정된 사람도 볼 수 없는 문서면 404 와 감사. 전 직원 문서는 봄."""
    reviewer = uuid.UUID(int=2098)
    raw = DEFAULT_WORKFLOW_POLICY.model_dump(mode="json")
    raw["review"]["designated_reviewers"] = [{"user_id": str(reviewer), "dept_codes": ["HR"], "doc_types": ["official_policy"], "can_approve": True, "can_reject": True}]

    async def run():
        async with isolated_db() as db, role_pool(db, "rag_app") as pool:
            await _apply_pr6_increments(db.owner)
            await _seed_users(db.owner)
            await db.owner.execute("INSERT INTO user_account (user_id, login_id, name, requested_dept_code, dept_code, role, status, approved_at)"
                                   " VALUES ($1, 'dsg-reviewer', '지정검수', 'FIN', 'FIN', 'employee', 'active', now())", reviewer)
            app = _make_app(pool)
            app.state.upload_review_policy = read_old(raw)
            people = {"admin": _ctx(ADMIN_UID, "ADMIN", "HR"), "reviewer": _ctx(reviewer, "EMPLOYEE", "FIN")}
            app.dependency_overrides[get_auth_context] = lambda: people[who]
            async with http(app) as client:
                for level, allowed, status in (("C", ["ALL_EMP"], 200), ("B", ["HR"], 404), ("A", ["HR"], 404)):
                    doc_id = f"DSG-{level}"
                    await _insert_doc(db.owner, doc_id, doc_id, dept="HR", level=level, allowed=allowed, review_needed=True, review_reason="low_confidence")
                    vid = await _insert_ver(db.owner, doc_id, "v1.0", "pending_review", head=_full_header(doc_id, title=doc_id, dept="HR", level=level, allowed=allowed),
                                            chunk_table="chunk_history")
                    who = "admin"
                    job = await client.post(f"{DOCS}/{doc_id}/versions/{vid}/approve")
                    assert job.status_code == 202, job.text
                    who = "reviewer"
                    assert (await client.get(f"{DOCS}/{doc_id}")).status_code == status, level
                    assert (await client.get(job.json()["status_url"])).status_code == status, level
            await later.drain()
            denied = await db.owner.fetch("SELECT detail_json->>'doc_id' AS doc, detail_json->>'reason' AS why FROM auth_audit_log WHERE action = 'acl_denied' ORDER BY created_at")
            assert [tuple(r) for r in denied] == [("DSG-B", "dept_forbidden")] * 2 + [("DSG-A", "grade_a_denied")] * 2
    asyncio.run(run())
