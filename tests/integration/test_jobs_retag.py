"""`retag`: 용어나 열람 값이 바뀐 청크만 다시 표시(실제 PG · `rag_pipeline` 계정, 용어 고치기는 실제 관리 API)."""
import asyncio
import itertools
import json
from datetime import date
from types import SimpleNamespace

import asyncpg
import pytest
from integration_common import apply_increment, fake_vec
from jobs_common import caller, wait_blocked
from test_api_documents_admin import _insert_doc, _insert_ver, _seed_users
from test_api_ontology_admin import CONCEPTS, _make_app, _seed as seed_ontology
from test_api_rate_limits import http, isolated_db, role_pool

from rag_pipeline import pack_ontology, retag_chunks
from rag_pipeline.index_dictionary import IndexDictionary, lock_dictionary
from rag_pipeline.jobs import __main__ as jobs, retag
from rag_shared.tokenize import tsv_source

HIT, MISS = "시험결재문서 를 제출한다", "연차 신청은 상신한다"
CHUNKS_SQL = """
SELECT chunk_id AS id, content, xmin::text AS xmin, tsv::text AS tsv, concept_ids, applied_dict_version FROM chunk
UNION ALL SELECT chunk_id, content, xmin::text, tsv::text, concept_ids, applied_dict_version FROM chunk_history
UNION ALL SELECT law_chunk_id, content, xmin::text, tsv::text, '{}', '' FROM law_chunk
"""


def _head(doc_id, **extra):
    return "---\n" + "".join(f"{k}: {v}\n" for k, v in ({"doc_id": doc_id, "title": doc_id} | extra).items()) + "---\n"


async def _add_chunks(owner, table, doc_id, tag, vid):
    for i, text in enumerate((HIT, MISS), 1):
        await owner.execute(
            f"INSERT INTO {table} (chunk_id, doc_id, version_id, chunk_index, section_path, content, tsv, embedding)"
            " VALUES ($1, $2, $3, $4, '제1조', $5, '', $6::halfvec)", f"{doc_id}::{tag}::c{i:03d}", doc_id, vid, i, text, str(fake_vec(text)))


async def _seed_doc(owner, doc_id, **header):
    """지금 판 v1.1 과 지난 판 v1.0. 판마다 용어가 든 청크와 관계없는 청크 하나씩."""
    await _insert_doc(owner, doc_id, doc_id)
    old = await _insert_ver(owner, doc_id, "v1.0", "archived", head=_head(doc_id, **header))
    new = await _insert_ver(owner, doc_id, "v1.1", "active", head=_head(doc_id, **header), current=True)
    await _add_chunks(owner, "chunk_history", doc_id, "v1.0", old)
    await _add_chunks(owner, "chunk", doc_id, "v1.1", new)


async def _seed_law(owner, code, status="active"):
    vid = await owner.fetchval("INSERT INTO law_reference (doc_code, law_version, title, effective_from, content_markdown, status)"
                               " VALUES ($1, 'v1', '시험법', $2, '-', $3) RETURNING law_version_id", code, date(2020, 1, 1), status)
    for i, text in enumerate((HIT, MISS), 1):
        await owner.execute("INSERT INTO law_chunk (law_chunk_id, law_version_id, doc_code, chunk_index, section_path, content, tsv, embedding)"
                            " VALUES ($1, $2, $3, $4, '제1조', $5, '', $6::halfvec)", f"{code}::c{i:03d}", vid, code, i, text, str(fake_vec(text)))


async def _rows(owner):
    return {r["id"]: dict(r) for r in await owner.fetch(CHUNKS_SQL)}


def _written(before, after):
    return {k for k in after if after[k]["xmin"] != before[k]["xmin"]}


async def _expected(owner, title, text):
    """지금 사전으로 새로 게시했을 때의 값."""
    await IndexDictionary.load(owner)
    return await owner.fetchval("SELECT to_tsvector('simple', $1)::text", tsv_source(title, "제1조", text))


async def _add_term(owner, concept_id, term, dict_version="v9.1"):
    await owner.execute("INSERT INTO ontology_concept (concept_id, dict_version, canonical_term, description, knowledge_pack, dept_owner,"
                        " security_level, allowed_depts) VALUES ($1, $2, $3, 'd', 'base', 'FIN', 'C', '{ALL_EMP}')", concept_id, dict_version, term)


@pytest.fixture
def scenario(monkeypatch, capsys):
    def run(fn):
        async def go():
            async with isolated_db() as db:
                await _seed_users(db.owner)
                await db.owner.execute("DELETE FROM ontology_concept")  # 기준 DB 의 사전과 시험 용어가 섞이지 않게
                await fn(db, caller(db, monkeypatch, capsys))
        asyncio.run(go())
    return run


def test_admin_edits_reach_current_past_and_law_chunks_and_nothing_else(scenario):
    async def go(db, call):
        owner = db.owner
        await apply_increment(owner, "20261221_01_rag_app_feedback_ontology_update")
        await seed_ontology(owner)
        await _seed_doc(owner, "RT-1")
        await _seed_law(owner, "LAW-ON")
        await _seed_law(owner, "LAW-OFF", "repealed")
        assert await call("retag") == (jobs.OK, 6, 0)  # 첫 실행: 시험이 비워 둔 tsv 를 모두 채움. 꺼진 법령은 그대로
        assert await call("retag") == (jobs.OK, 0, 0)
        hits = {"RT-1::v1.0::c001", "RT-1::v1.1::c001", "LAW-ON::c001"}
        async with role_pool(db, "rag_app") as app, http(_make_app(app)) as client:
            edits = [
                (client.post, CONCEPTS, {"concept_id": "CON-RT-1", "canonical_term": "시험결재문서", "description": "d"}, ["CON-RT-1"], hits),
                # 대표어는 그대로라 토큰은 같고, 다른 말을 더해도 관계없는 청크는 쓰지 않음
                (client.patch, f"{CONCEPTS}/CON-RT-1", {"synonyms": ["연차"]}, ["CON-RT-1"], {"RT-1::v1.0::c002", "RT-1::v1.1::c002"}),
                (client.post, f"{CONCEPTS}/CON-RT-1/revoke", {}, [], None),
            ]
            for send, url, body, concepts, wrote in edits:
                before = await _rows(owner)
                response = await send(url, json=body)
                assert response.status_code in (200, 201), response.text
                code, done, failed = await call("retag")
                after = await _rows(owner)
                changed = _written(before, after)
                assert (code, done, failed) == (jobs.OK, len(changed), 0)
                assert changed == wrote if wrote is not None else changed >= hits
                for k in hits:
                    title = "시험법" if k.startswith("LAW") else "RT-1"
                    assert after[k]["tsv"] == await _expected(owner, title, HIT)
                    assert k.startswith("LAW") or after[k]["concept_ids"] == concepts
                assert await call("retag") == (jobs.OK, 0, 0)
        # 관계없는 용어가 든 새 사전 판: 판 글자는 바뀌지만 아무 청크도 쓰지 않음
        before = await _rows(owner)
        await _add_term(owner, "CON-RT-2", "무관한낱말")
        assert await call("retag") == (jobs.OK, 0, 0) and _written(before, await _rows(owner)) == set()
    scenario(go)


def test_grade_change_committed_after_the_run_is_caught_next_time(scenario):
    async def go(db, call):
        owner = db.owner
        await _add_term(owner, "CON-RT-1", "시험결재문서")
        await _seed_doc(owner, "RT-1")
        await _seed_doc(owner, "RT-2")
        other = await asyncpg.connect(db.dsn("postgres"))
        try:
            async with other.transaction():  # 실행 앞에 시작해 실행 뒤에 커밋
                await other.execute("UPDATE document SET is_discoverable = false WHERE doc_id = 'RT-NONE'")
                assert await call("retag") == (jobs.OK, 8, 0)
                await other.execute("UPDATE document SET security_level = 'A', allowed_depts = '{FIN}' WHERE doc_id = 'RT-1'")
            before = await _rows(owner)
            assert before["RT-1::v1.1::c001"]["concept_ids"] == ["CON-RT-1"]
            assert await call("retag") == (jobs.OK, 2, 0)
            after = await _rows(owner)
            assert _written(before, after) == {"RT-1::v1.0::c001", "RT-1::v1.1::c001"}
            assert all(after[k]["concept_ids"] == [] for k in _written(before, after))
        finally:
            await other.close()
    scenario(go)


def test_pending_and_rejected_versions_stay_and_an_unreadable_header_uses_the_document_title(scenario):
    async def go(db, call):
        owner = db.owner
        await _add_term(owner, "CON-RT-1", "시험결재문서")
        await _seed_doc(owner, "RT-1")
        for tag, status in (("v2.0", "pending_review"), ("v2.1", "rejected")):
            vid = await _insert_ver(owner, "RT-1", tag, status, head=_head("RT-1", security_level="A"))
            await _add_chunks(owner, "chunk_history", "RT-1", tag, vid)
        unreadable = {"RT-DATE": "2026-13-45", "RT-DEEP": "[" * 3000}
        for doc_id, value in unreadable.items():
            await _seed_doc(owner, doc_id, effective_from=value)
            await owner.execute("UPDATE document SET title = $1 || ' 문서' WHERE doc_id = $1", doc_id)
        assert await call("retag") == (jobs.OK, 12, 0)
        rows = await _rows(owner)
        assert {k for k, r in rows.items() if r["tsv"]} == {f"{d}::{t}::c00{i}" for d in ("RT-1", *unreadable) for t in ("v1.0", "v1.1") for i in (1, 2)}
        for doc_id in unreadable:
            row = rows[f"{doc_id}::v1.1::c001"]
            assert (row["tsv"], row["concept_ids"]) == (await _expected(owner, f"{doc_id} 문서", HIT), ["CON-RT-1"])
        assert await call("retag") == (jobs.OK, 0, 0)
    scenario(go)


def _ticks(monkeypatch, n):
    """판을 n - 1 개 보고 나면 시간이 다 됨."""
    monkeypatch.setattr(retag, "BUDGET_S", n)
    monkeypatch.setattr(retag, "time", SimpleNamespace(monotonic=itertools.count().__next__))


async def _sweep(owner):
    return json.loads(await owner.fetchval("SELECT metadata_json::text FROM pipeline_checkpoint WHERE pipeline_name = 'retag'"))


def test_stops_at_the_time_limit_and_continues_from_there_when_the_dictionary_changes(scenario, monkeypatch):
    async def go(db, call):
        owner = db.owner
        await _add_term(owner, "CON-RT-1", "시험결재문서")
        for i in range(3):
            await _seed_doc(owner, f"RT-{i}")
        await _seed_law(owner, "LAW-ON")

        _ticks(monkeypatch, 4)
        assert await call("retag") == (jobs.OK, 6, 0)  # 판 셋
        first = await _sweep(owner)
        _ticks(monkeypatch, 3)
        assert await call("retag") == (jobs.OK, 4, 0)  # 이어서 둘. 다시 보지 않음
        assert (await _sweep(owner))["started_at"] == first["started_at"]
        await _add_term(owner, "CON-RT-2", "연차")  # 끝나기 전에 사전이 바뀜 → 그 자리에서 끝까지, 그다음 앞쪽
        _ticks(monkeypatch, 100)
        assert await call("retag") == (jobs.OK, 2 + 2 + 5, 0)  # 남은 판 하나 · 법령 + 이미 지나간 판의 연차 청크
        rows = await _rows(owner)
        assert all(r["concept_ids"] == (["CON-RT-1"] if r["content"] == HIT else ["CON-RT-2"])
                   for k, r in rows.items() if not k.startswith("LAW"))
        assert all(r["tsv"] for r in rows.values())
        state = await _sweep(owner)
        assert state["finished"] and state["started_at"] > first["started_at"]
    scenario(go)


def test_dictionary_edited_between_versions_never_leaves_old_terms(scenario, monkeypatch):
    async def go(db, call):
        owner = db.owner
        for i in range(3):
            await _seed_doc(owner, f"RT-{i}")
        original, calls = retag.retag_one, []

        async def edit_after_first(conn, dictionary, stage, row):
            if len(calls) == 1:
                side = await asyncpg.connect(db.dsn("postgres"))
                await _add_term(side, "CON-RT-1", "시험결재문서")
                await side.close()
            calls.append(row["id"])
            return await original(conn, dictionary, stage, row)
        monkeypatch.setattr(retag, "retag_one", edit_after_first)
        code, _, failed = await call("retag")
        assert (code, failed) == (jobs.OK, 0) and len(calls) == 2 + 6  # 하나 끝 · 하나에서 알아챔 · 남은 다섯 · 앞의 하나
        assert all(r["concept_ids"] == ["CON-RT-1"] for r in (await _rows(owner)).values() if r["content"] == HIT)
    scenario(go)


def test_a_dictionary_edited_every_day_still_reaches_every_chunk(scenario, monkeypatch):
    """하루에 판 넷(전체 열둘 + 법령)까지만 보고 날마다 용어가 하나씩 더해져도 뒤쪽 판이 밀리지 않음."""
    async def go(db, call):
        owner, never = db.owner, []
        for i in range(6):
            await _seed_doc(owner, f"RT-{i}")
        await _seed_law(owner, "LAW-ON")
        for day, term in enumerate(["낱말하나", "낱말둘", "낱말셋", "낱말넷", "연차", "시험결재문서"]):
            await _add_term(owner, f"CON-{day}", term)
            _ticks(monkeypatch, 5)
            assert (await call("retag"))[0] == jobs.OK
            never.append(sum(not r["tsv"] for r in (await _rows(owner)).values()))
        assert never == [18, 10, 2, 0, 0, 0]
        days = 0
        while not (await _sweep(owner))["finished"]:
            _ticks(monkeypatch, 5)
            assert (await call("retag"))[0] == jobs.OK
            days += 1
        assert days <= 4  # 사전이 멈춘 뒤 한 바퀴
        for k, r in (await _rows(owner)).items():
            assert r["tsv"] == await _expected(owner, "시험법" if k.startswith("LAW") else k.split("::")[0], r["content"])
            assert k.startswith("LAW") or r["concept_ids"] == (["CON-5"] if r["content"] == HIT else ["CON-4"])
        _ticks(monkeypatch, 100)
        assert await call("retag") == (jobs.OK, 0, 0)
        assert (await _sweep(owner))["since"] is not None
    scenario(go)


def test_a_document_held_by_someone_is_left_for_the_next_run(scenario, monkeypatch):
    async def go(db, call):
        owner = db.owner
        await _seed_doc(owner, "RT-1")
        await _seed_doc(owner, "RT-2")
        monkeypatch.setattr(jobs, "LOCK_TIMEOUT", "300ms")
        other = await asyncpg.connect(db.dsn("postgres"))
        try:
            async with asyncio.timeout(20), other.transaction():
                await other.execute("SELECT 1 FROM document WHERE doc_id = 'RT-1' FOR UPDATE")
                assert await call("retag") == (jobs.FAILED, 4, 2)
        finally:
            await other.close()
        assert await call("retag") == (jobs.OK, 4, 0)
    scenario(go)


def test_waits_for_an_open_edit_and_a_database_error_is_done_again(scenario):
    async def go(db, call):
        owner = db.owner
        await _seed_doc(owner, "RT-1")
        await _seed_doc(owner, "RT-2")
        # 오래전에 고친 문서로: 방금 고친 문서는 다시 하기를 빠뜨려도 "최근에 고친 문서"로 잡힘
        await owner.execute("ALTER TABLE document DISABLE TRIGGER trg_document_updated_at")
        await owner.execute("UPDATE document SET updated_at = now() - interval '9 days'")
        await owner.execute("""
            CREATE FUNCTION stop_1() RETURNS trigger LANGUAGE plpgsql AS $f$ BEGIN RAISE EXCEPTION 'stop'; END $f$;
            CREATE TRIGGER stop_1 BEFORE UPDATE ON chunk FOR EACH ROW WHEN (NEW.doc_id = 'RT-1') EXECUTE FUNCTION stop_1()""")
        other = await asyncpg.connect(db.dsn("postgres"))
        try:
            async with other.transaction():
                await lock_dictionary(other, shared=False)
                await _add_term(other, "CON-RT-1", "시험결재문서")
                job = asyncio.create_task(call("retag"))
                await wait_blocked(owner, "retag", job)
            assert await job == (jobs.FAILED, 6, 1)
        finally:
            await other.close()
        await owner.execute("DROP TRIGGER stop_1 ON chunk")
        assert await call("retag") == (jobs.OK, 2, 0)  # 사전이 그대로여도 못 한 판을 다시 봄
        assert await call("retag") == (jobs.OK, 0, 0)
    scenario(go)


def test_what_an_install_wrote_is_checked_again_even_if_the_old_dictionary_comes_back(monkeypatch, capsys):
    """팩을 설치하고 그날 회수하면 지문은 어제와 같음. 설치가 새 용어로 쓴 청크도 되돌아와야 함."""
    async def go():
        async with isolated_db() as db, role_pool(db, "rag_pipeline", max_size=2) as pipe:
            owner, call = db.owner, caller(db, monkeypatch, capsys)
            await _seed_users(owner)
            await owner.execute("DELETE FROM ontology_concept")
            await _add_term(owner, "CON-0", "무관한낱말")
            await _seed_doc(owner, "RV-1")
            await _seed_law(owner, "LAW-RV")
            assert (await call("retag"))[0] == jobs.OK and await call("retag") == (jobs.OK, 0, 0)
            await owner.execute("SET session_replication_role = replica; UPDATE document SET updated_at = now() - interval '9 days';"
                                " SET session_replication_role = DEFAULT")
            before = await _rows(owner)
            term = dict(await owner.fetchrow(f"SELECT {', '.join(pack_ontology.CONCEPT)} FROM ontology_concept")) | {
                "concept_id": "CON-NEW", "canonical_term": "시험결재문서", "dict_version": "v9.2"}
            async with pipe.acquire() as conn, conn.transaction():
                await lock_dictionary(conn, shared=False)
                assert min(await pack_ontology.write_ontology(conn, [term])) > 0
            await owner.execute("UPDATE ontology_concept SET status = 'revoked' WHERE concept_id = 'CON-NEW'")
            assert (await call("retag"))[1] > 0
            after = await _rows(owner)
            assert {k: (r["tsv"], r["concept_ids"]) for k, r in after.items()} == {k: (r["tsv"], r["concept_ids"]) for k, r in before.items()}
            assert await call("retag") == (jobs.OK, 0, 0)
    asyncio.run(go())


def test_an_install_during_the_sweep_is_not_forgotten_when_the_sweep_ends(monkeypatch, capsys):
    async def go():
        async with isolated_db() as db:
            owner, call = db.owner, caller(db, monkeypatch, capsys)
            await _seed_users(owner)
            await _seed_doc(owner, "RV-2")
            real, seen = retag.retag_one, []

            async def install_meanwhile(*args):
                if not seen:  # 법령 적재처럼 사전은 그대로 두고 표시만 남김
                    conn = await asyncpg.connect(db.dsn("rag_pipeline"))
                    await retag_chunks.look_again(conn)
                    await conn.close()
                seen.append(1)
                return await real(*args)
            monkeypatch.setattr(retag, "retag_one", install_meanwhile)
            state = "SELECT metadata_json->>'fingerprint' FROM pipeline_checkpoint WHERE pipeline_name = 'retag'"
            assert (await call("retag"))[0] == jobs.OK and await owner.fetchval(state) == ""
            first = len(seen)
            assert (await call("retag"))[0] == jobs.OK and len(seen) >= 2 * first and await owner.fetchval(state) != ""  # 모두 다시 봄
    asyncio.run(go())
