"""닫혔던 문서가 다시 열리면 그 문서에서 나온 용어도 켜짐(증분 20261225_02 의 `fn_sync_doc_acl_to_semantics`).
실제 종료 작업 · 되살리기 · 새 판 게시를 `rag_pipeline` 계정으로 지나감."""
import asyncio
import random
from datetime import date, timedelta
from uuid import UUID

import asyncpg
import pytest
from jobs_common import caller
from test_api_documents_admin import _insert_doc, _insert_ver
from test_api_rate_limits import isolated_db, role_pool
from test_ingest_reservation_recovery import rustfs
from test_pipeline_management import DOC, enqueue, one, outcome, prepare, tokenizer, upload
from test_pipeline_worker import CountingEmbedder, doc

from rag_pipeline import worker
from rag_pipeline.jobs import __main__ as jobs
from rag_pipeline.storage import OriginalStore, S3Storage
from rag_shared.current_version import today_kst

__all__ = ["tokenizer"]
EXTRA = "step_next: [T-FIN]\nrequired_form_id: T-HR\n"
END = date(2035, 1, 1)


async def _terms(owner):
    return {r["concept_id"]: (r["is_active"], r["security_level"], r["allowed_depts"]) for r in await owner.fetch(
        "SELECT concept_id, is_active, security_level, allowed_depts FROM ontology_concept WHERE source_doc_id = $1", DOC)}


async def _edges(owner):
    """켜진 연결. 같은 연결이 두 벌이면 목록에 두 번 나옴."""
    return [tuple(r) for r in await owner.fetch(
        "SELECT relation_type, object_key, evidence_version_id FROM knowledge_assertion WHERE source_doc_id = $1 AND is_active ORDER BY 1, 2", DOC)]


async def _set(owner, level, depts):
    await owner.execute("UPDATE document SET security_level = $2, allowed_depts = $3 WHERE doc_id = $1", DOC, level, depts)


async def _start(db, pool, s3, raw, tok):
    """게시된 문서 하나와, 그 문서에서 나온 승인 · 회수 · 후보 용어, 다른 출처의 꺼진 용어."""
    await prepare(db.owner)
    task = worker.Worker(pool, OriginalStore(S3Storage(s3, raw)), CountingEmbedder(), tok)
    job = await upload(pool, s3, raw, doc(DOC, start="2024-01-01", extra=EXTRA))
    await one(task, pool)
    vid = (await outcome(db.owner, UUID(job.job_id)))["version_id"]
    await _set(db.owner, "B", ["FIN", "HR"])
    await db.owner.execute("""
        INSERT INTO ontology_concept (concept_id, canonical_term, description, knowledge_pack, source_doc_id, security_level, allowed_depts, status, is_active)
        SELECT 'T-' || status, '시험 ' || status, 'd', 'base', $1, 'B', '{FIN,HR}'::text[], status, true FROM unnest(ARRAY['approved', 'revoked', 'candidate']) AS status
        UNION ALL SELECT 'T-other', '시험 다른 출처', 'd', 'base', NULL, 'C', '{ALL_EMP}'::text[], 'approved', false""", DOC)
    return task, vid


async def _expire(owner, call, vid):
    await owner.execute("UPDATE document_version SET effective_to = $2 WHERE version_id = $1", vid, today_kst() - timedelta(days=1))
    assert await call("expire_due") == (jobs.OK, 1, 0)


def _run(steps, tokenizer):
    async def go(s3, raw):
        async with isolated_db() as db, role_pool(db, "rag_pipeline", max_size=2) as pool, role_pool(db, "rag_app") as app:
            await steps(db, pool, app, s3, raw, *await _start(db, pool, s3, raw, tokenizer))
    with rustfs() as fixture:
        asyncio.run(go(*fixture))


def test_reactivated_document_gets_its_approved_terms_back_with_its_present_access(tokenizer, monkeypatch, capsys):
    async def steps(db, pool, app, s3, raw, task, vid):
        owner, edges = db.owner, await _edges(db.owner)
        assert len(edges) == 2
        await _expire(owner, caller(db, monkeypatch, capsys), vid)
        assert not any(on for on, _, _ in (await _terms(owner)).values()) and await _edges(owner) == []
        await _set(owner, "B", ["FIN"])  # 닫혀 있는 동안 좁힘
        await enqueue(owner, app, vid, "reactivate", end=END)
        await one(task, pool)
        assert await owner.fetchval("SELECT current_version_id FROM document WHERE doc_id = $1", DOC) == vid
        assert await _terms(owner) == {"T-approved": (True, "B", ["FIN"]), "T-revoked": (False, "B", ["FIN"]), "T-candidate": (False, "B", ["FIN"])}
        assert await _edges(owner) == edges  # 연결은 새 줄 한 벌
        assert await owner.fetchval("SELECT is_active FROM ontology_concept WHERE concept_id = 'T-other'") is False
    _run(steps, tokenizer)


def test_unpublished_then_corrected_document_gets_its_terms_back(tokenizer):
    async def steps(db, pool, app, s3, raw, task, vid):
        owner = db.owner
        await owner.execute("UPDATE document_version SET version_status = 'archived', effective_to = $2 WHERE version_id = $1", vid, today_kst())
        await owner.execute("UPDATE document SET current_version_id = NULL WHERE doc_id = $1", DOC)
        assert (await _terms(owner))["T-approved"][0] is False
        await _set(owner, "B", ["FIN"])
        job = await upload(pool, s3, raw, doc(DOC, start="2025-01-01", extra=EXTRA, body="## 제1조\n고친 본문입니다.\n"))
        await one(task, pool)
        result = await outcome(owner, UUID(job.job_id))
        assert result["outcome"] == "done", result
        assert {k: on for k, (on, _, _) in (await _terms(owner)).items()} == {"T-approved": True, "T-revoked": False, "T-candidate": False}
        assert (await _terms(owner))["T-approved"][1:] == ("B", ["FIN"])
        assert [e[2] for e in await _edges(owner)] == [result["version_id"]] * 2
    _run(steps, tokenizer)


def test_terms_of_a_grade_a_document_stay_off(tokenizer, monkeypatch, capsys):
    async def steps(db, pool, app, s3, raw, task, vid):
        owner = db.owner
        await _expire(owner, caller(db, monkeypatch, capsys), vid)
        await _set(owner, "A", ["FIN"])
        await enqueue(owner, app, vid, "reactivate", end=END)
        await one(task, pool)
        assert await owner.fetchval("SELECT current_version_id FROM document WHERE doc_id = $1", DOC) == vid
        assert not any(on for on, _, _ in (await _terms(owner)).values()) and await _edges(owner) == []
        async with pool.acquire() as conn:
            with pytest.raises(asyncpg.InsufficientPrivilegeError):  # 트리거를 직접 부를 수 없음
                await conn.execute("SELECT fn_sync_doc_acl_to_semantics()")
    _run(steps, tokenizer)


FITS = ("c.security_level <= d.security_level AND ('PUBLIC' = ANY(d.allowed_depts) OR ('ALL_EMP' = ANY(d.allowed_depts)"
        " AND NOT 'PUBLIC' = ANY(c.allowed_depts)) OR c.allowed_depts <@ d.allowed_depts)")


def test_reopening_never_widens_a_term_and_never_leaves_one_wider_than_its_document():
    """문서보다 좁게 정한 용어(팩만 만들 수 있음)는 그대로 켜고, 닫힌 동안 문서를 좁혀 벗어난 용어만 문서의 값으로."""
    async def go():
        async with isolated_db() as db:
            owner = db.owner
            await _insert_doc(owner, DOC, DOC, level="D", allowed=("PUBLIC",))
            vid = await _insert_ver(owner, DOC, "v1.0", "active", current=True)
            await owner.execute("""
                INSERT INTO ontology_concept (concept_id, canonical_term, description, source_doc_id, security_level, allowed_depts, status)
                VALUES ('T-doc', 'a', 'd', $1, 'D', '{PUBLIC}', 'approved'), ('T-all', 'b', 'd', $1, 'C', '{ALL_EMP}', 'approved'),
                       ('T-hr', 'c', 'd', $1, 'B', '{HR}', 'approved'), ('T-rev', 'e', 'd', $1, 'D', '{PUBLIC}', 'revoked')""", DOC)

            async def pointer(version):
                await owner.execute("UPDATE document SET current_version_id = $2 WHERE doc_id = $1", DOC, version)
            await owner.execute("UPDATE ontology_concept SET is_active = false WHERE concept_id = 'T-rev'")
            before = await _terms(owner)
            await pointer(None)
            await pointer(vid)
            assert await _terms(owner) == before  # 아무도 열람 값을 바꾸지 않았으면 닫기 전 그대로
            await pointer(None)
            await _set(owner, "B", ["FIN", "HR"])
            await pointer(vid)
            assert await _terms(owner) == {"T-doc": (True, "B", ["FIN", "HR"]), "T-all": (True, "B", ["FIN", "HR"]), "T-hr": (True, "B", ["HR"]),
                                           "T-rev": (False, "B", ["FIN", "HR"])}
            pick = random.Random(20261226)
            for _ in range(300):
                step, level = pick.choice(["access", "close", "open", "open", "term"]), pick.choice("ABCD")
                depts = {"C": ["ALL_EMP"], "D": ["PUBLIC"]}.get(level) or sorted(pick.sample(["FIN", "HR", "LGL"], pick.randint(1, 3)))
                if step == "access":
                    await _set(owner, level, depts)
                elif step == "term":  # 닫힌 문서의 용어를 아무 값으로
                    await owner.execute("UPDATE ontology_concept c SET security_level = $1, allowed_depts = $2 FROM document d WHERE d.doc_id = c.source_doc_id"
                                        " AND d.current_version_id IS NULL AND c.concept_id = $3", level if level != "A" else "B", depts, pick.choice(["T-doc", "T-hr", "T-rev"]))
                else:
                    await pointer(vid if step == "open" else None)
                assert not await owner.fetch("SELECT 1 FROM ontology_concept c JOIN document d ON d.doc_id = c.source_doc_id WHERE c.is_active"
                                             f" AND (c.status <> 'approved' OR d.current_version_id IS NULL OR d.security_level = 'A' OR NOT ({FITS}))"), step
                if step == "open":  # 꺼진 채 남은 용어도 나중에 켜질 때 넓지 않게
                    assert not await owner.fetch("SELECT 1 FROM ontology_concept c JOIN document d ON d.doc_id = c.source_doc_id"
                                                 f" WHERE d.security_level <> 'A' AND NOT ({FITS})")
    asyncio.run(go())


def test_a_term_set_narrower_stays_narrower_through_grade_a_and_a_wider_document():
    """문서와 값이 같던 용어는 문서를 따라가고, 좁게 정한 용어는 문서의 새 값을 벗어날 때만 문서 값으로."""
    async def go():
        async with isolated_db() as db:
            owner = db.owner
            await _insert_doc(owner, DOC, DOC, level="D", allowed=("PUBLIC",))
            vid = await _insert_ver(owner, DOC, "v1.0", "active", current=True)
            await owner.execute("""
                INSERT INTO ontology_concept (concept_id, canonical_term, description, source_doc_id, security_level, allowed_depts, status)
                VALUES ('T-same', 'a', 'd', $1, 'D', '{PUBLIC}', 'approved'), ('T-staff', 'b', 'd', $1, 'C', '{ALL_EMP}', 'approved'),
                       ('T-hr', 'c', 'd', $1, 'B', '{HR}', 'approved')""", DOC)
            before = await _terms(owner)

            async def access():
                return {k: (level, depts) for k, (_, level, depts) in (await _terms(owner)).items()}
            await _set(owner, "A", ["HR"])
            await _set(owner, "D", ["PUBLIC"])
            for version in (None, vid):  # 닫았다 열면 켜짐
                await owner.execute("UPDATE document SET current_version_id = $2 WHERE doc_id = $1", DOC, version)
            assert await _terms(owner) == before
            await _set(owner, "B", ["HR", "FIN"])
            assert await access() == {"T-same": ("B", ["HR", "FIN"]), "T-staff": ("B", ["HR", "FIN"]), "T-hr": ("B", ["HR"])}
            await owner.execute("UPDATE ontology_concept SET allowed_depts = '{FIN,HR}' WHERE concept_id = 'T-same'")  # 적힌 차례만 다름
            await _set(owner, "C", ["ALL_EMP"])
            assert await access() == {"T-same": ("C", ["ALL_EMP"]), "T-staff": ("C", ["ALL_EMP"]), "T-hr": ("B", ["HR"])}
            await _set(owner, "B", ["FIN"])
            assert await access() == dict.fromkeys(("T-same", "T-staff", "T-hr"), ("B", ["FIN"]))
    asyncio.run(go())


def test_terms_after_grade_a_follow_the_company_setting():
    async def go():
        async with isolated_db() as db, role_pool(db, "rag_app") as app:
            owner = db.owner
            await _insert_doc(owner, DOC, DOC)
            await _insert_ver(owner, DOC, "v1.0", "active", current=True)
            await owner.execute("INSERT INTO ontology_concept (concept_id, canonical_term, description, source_doc_id, status)"
                                " VALUES ('T-on', 'a', 'd', $1, 'approved'), ('T-rev', 'b', 'd', $1, 'revoked')", DOC)

            async def lowered():
                for level, depts in (("A", ["HR"]), ("B", ["FIN"])):
                    await app.execute("UPDATE document SET security_level = $2, allowed_depts = $3 WHERE doc_id = $1", DOC, level, depts)
                    if level == "A":
                        assert not any(on for on, _, _ in (await _terms(owner)).values())
                return await _terms(owner)
            off = {"T-on": (False, "B", ["FIN"]), "T-rev": (False, "B", ["FIN"])}
            assert await lowered() == off  # 정하지 않은 회사
            for value, want in (("true", off | {"T-on": (True, "B", ["FIN"])}), ("false", off)):
                await app.execute("INSERT INTO system_setting (setting_key, setting_value) VALUES ('document_terms', $1::jsonb) ON CONFLICT (setting_key)"
                                  " DO UPDATE SET setting_value = EXCLUDED.setting_value", f'{{"turn_on_after_grade_a": {value}}}')
                assert await lowered() == want
    asyncio.run(go())
