"""워커의 사전 따라가기(`dictionary_watch`): 용어가 바뀌면 다음 새벽을 기다리지 않고 지금 판 청크가 새 용어를 따라옴
(실제 PG · `rag_pipeline`, 용어와 문서는 실제 관리 API · 작업 · 워커로 바꿈)."""
import asyncio
import json
import threading
import time
from datetime import date

import asyncpg
import pytest
import test_api_ontology_admin as ontology_admin
import test_pipeline_management as management
from fakes import TUNING
from integration_common import FakeEmbedder, apply_increment
from jobs_common import caller
from storage_fakes import MemoryOriginalStore
from test_api_documents_admin import DOCS, _as, _insert_doc, _insert_ver, _make_app, _seed_users
from test_api_rate_limits import http, isolated_db, role_pool
from test_jobs_retag import HIT, _add_term, _expected, _rows, _seed_doc, _seed_law, _written
from test_pipeline_management import enqueue, one, prepare, tokenizer
from test_pipeline_worker import CountingEmbedder
from test_retrieve import REQUESTERS, cfg

from readers import default_reader
from rag_api.knowledge_engine import term_stats
from rag_api.knowledge_engine.pg_backend import build_pg_search
from rag_api.knowledge_engine.types import RetrievalQuery
from rag_api.qa.evidence import Question, judge
from rag_api.settings import ontology
from rag_pipeline import dictionary_watch, pack_ontology, retag_chunks, worker
from rag_pipeline.dictionary_watch import follow_dictionary
from rag_pipeline.index_dictionary import IndexDictionary, dictionary_fingerprint, index_concepts, lock_dictionary
from rag_pipeline.jobs import Tally, __main__ as jobs, expiry, retag
from rag_shared.current_version import today_kst
from rag_shared.policy.protection import Gate
from rag_shared.policy_settings import DEFAULTS
from rag_shared.tokenize import load_dictionary, tokenize_ko

__all__ = ["tokenizer"]
CONCEPTS, END, PAST = ontology_admin.CONCEPTS, date(2035, 1, 1), date(2026, 12, 24)
TERM, QUESTION = "법인카드 정산", "법인카드 정산은 언제까지 하나요"
HEAD = ("---\ndoc_id: {0}\ntitle: {0}\ndoc_type: official_policy\nsource_tier: 1\nknowledge_pack: base\ndept_owner: FIN\n"
        "allowed_depts: [ALL_EMP]\nsecurity_level: C\neffective_from: 2026-01-01\nclassification_method: manual_frontmatter\n---\n")
BODIES = {"CARD-SRC": "법인카드 정산은 매월 말일까지 한다", "CARD-B": "부서장은 법인카드 정산 내역을 확인한다",
          "CARD-C": "법인카드 정산이 늦으면 한도를 줄인다", "ETC-1": "연차 신청은 사흘 전에 한다"}
WAITING = ("SELECT EXISTS (SELECT FROM pg_locks WHERE locktype = 'advisory' AND NOT granted"  # 이 DB 에서 사전 잠금을 기다리는 쪽이 있음
           " AND database = (SELECT oid FROM pg_database WHERE datname = current_database()))")
SAVED = "SELECT metadata_json::text FROM pipeline_checkpoint WHERE pipeline_name = 'dictionary-applied'"


async def _saved(owner):
    return json.loads(await owner.fetchval(SAVED))


async def _card_documents(owner):
    vids = {}
    for doc_id, body in BODIES.items():
        await _insert_doc(owner, doc_id, doc_id, level="C", allowed=("ALL_EMP",))
        vids[doc_id] = await _insert_ver(owner, doc_id, "v1.0", "active", head=HEAD.format(doc_id), body=body, current=True, chunk_table="chunk")
    return vids


async def _source_term(owner):
    await owner.execute("INSERT INTO ontology_concept (concept_id, canonical_term, description, source_doc_id, allowed_depts, security_level)"
                        " VALUES ('CON-CARD', $1, 'd', 'CARD-SRC', '{ALL_EMP}', 'C')", TERM)


@pytest.fixture
def scenario():
    """빈 사전의 DB. `run(fn)` 은 `await fn(db, 워커 계정 풀)`."""
    def run(fn):
        async def go():
            async with isolated_db() as db, role_pool(db, "rag_pipeline", max_size=3) as pipe:
                await _seed_users(db.owner)
                await db.owner.execute("DELETE FROM ontology_concept")
                await fn(db, pipe)
        asyncio.run(go())
    return run


def test_search_and_answer_recover_within_one_round_however_the_term_changed(scenario, tokenizer, monkeypatch, capsys):
    table = []

    async def go(db, pipe):
        owner, call = db.owner, caller(db, monkeypatch, capsys)
        await prepare(owner)
        await apply_increment(owner, "20261209_01_review_task_update_grant")
        await apply_increment(owner, "20261221_01_rag_app_feedback_ontology_update")
        await ontology_admin._seed(owner)
        await owner.execute("DELETE FROM ontology_concept")
        await IndexDictionary.load(owner)
        vids = await _card_documents(owner)
        monkeypatch.setattr(management, "DOC", "CARD-SRC")
        task = worker.Worker(pipe, MemoryOriginalStore(), CountingEmbedder(), tokenizer)
        monkeypatch.setattr(ontology, "_current", None)
        async with role_pool(db, "rag_app") as app, http(ontology_admin._make_app(app)) as terms, http(_make_app(app)) as documents:
            async def look():
                """(키워드로 찾은 문서, 답변 가능). 서버가 몇 초마다 하는 사전 읽기 · 통계 읽기를 한 뒤."""
                await ontology.reload_if_changed(owner)
                bundle = build_pg_search(app, FakeEmbedder(), cfg(), waits=False)
                found = await bundle.engine.retrieve(RetrievalQuery(QUESTION, gate=Gate.READ, tuning=TUNING), default_reader(REQUESTERS["hr"]), today=today_kst())
                await term_stats.refresh(bundle.keyword)
                lacking = judge(found, Question(tokenize_ko(QUESTION)), term_stats.current(), DEFAULTS["answer_evidence"].model_copy(update={"similarity_min": 1e-9})).lacking
                return sorted({c.doc.doc_id for c in found.chunks if c.bm25}), not lacking

            async def sent(request):
                response = await request
                assert response.status_code in (200, 201), response.text

            async def expire():
                await owner.execute("UPDATE document_version SET effective_to = $2 WHERE version_id = $1", vids["CARD-SRC"], PAST)
                assert await call("expire_due") == (jobs.OK, 1, 0)

            async def reactivate():
                await enqueue(owner, app, vids["CARD-SRC"], "reactivate", end=END)
                await one(task, pipe)

            async def lower_with_setting():
                await app.execute("INSERT INTO system_setting (setting_key, setting_value) VALUES ('document_terms', '{\"turn_on_after_grade_a\": true}')")
                await access("C", ["ALL_EMP"])

            def access(level, depts):
                return sent(documents.patch(f"{DOCS}/CARD-SRC/acl", json={"security_level": level, "allowed_depts": depts, "reason": "시험"},
                                            headers=_as("company_admin")))
            every, others = ["CARD-B", "CARD-C", "CARD-SRC"], ["CARD-B", "CARD-C"]
            assert await follow_dictionary(pipe) == 0 and await look() == (every, True)
            await terms.post(CONCEPTS, json={"concept_id": "CON-2", "canonical_term": "업무추진카드", "description": "d"})
            await follow_dictionary(pipe)
            steps = [
                ("관리 API 로 용어를 추가", lambda: sent(terms.post(CONCEPTS, json={"concept_id": "CON-1", "canonical_term": TERM, "description": "d"})), every),
                ("관리 API 로 용어를 회수", lambda: sent(terms.post(f"{CONCEPTS}/CON-1/revoke", json={})), every),
                ("관리 API 로 표기를 고침(동의어 더함)", lambda: sent(terms.patch(f"{CONCEPTS}/CON-2", json={"synonyms": [TERM]})), every),
                ("관리 API 로 표기를 고침(동의어 뺌)", lambda: sent(terms.patch(f"{CONCEPTS}/CON-2", json={"synonyms": []})), every),
                ("문서에서 나온 용어가 들어옴", lambda: _source_term(owner), every),
                ("자동 종료로 꺼짐", expire, others),
                ("되살리기로 켜짐", reactivate, every),
                ("급히 내리기로 꺼짐", lambda: sent(documents.post(f"{DOCS}/CARD-SRC/unpublish", json={"reason": "시험"}, headers=_as("admin"))), others),
                ("다시 되살리기로 켜짐", reactivate, every),
                ("A급으로 올려 꺼짐", lambda: access("A", ["FIN"]), others),
                ("`document_terms` 를 켜고 내려 켜짐", lower_with_setting, every),
            ]
            for label, change, want in steps:
                await change()
                before = await look()
                await follow_dictionary(pipe)
                table.append((label, before, await look(), want))
                assert await follow_dictionary(pipe) == 0
    scenario(go)
    with capsys.disabled():
        print()
        for label, before, after, _ in table:
            print("[완료 판정]", label, "| 한 바퀴 앞", before, "| 한 바퀴 뒤", after)
    for label, before, after, want in table:
        assert after == (want, True), label
        assert before != after, f"{label}: 사전만 바뀌고 청크는 그대로인 때를 지나지 않음"


def test_only_present_versions_holding_a_changed_term_are_written(scenario):
    async def go(db, pipe):
        owner = db.owner
        for doc_id in ("W-1", "W-2"):
            await _seed_doc(owner, doc_id)
        await _seed_law(owner, "LAW-ON")
        await _seed_law(owner, "LAW-OFF", "repealed")
        blank = await _rows(owner)
        assert await follow_dictionary(pipe) == 0 and _written(blank, await _rows(owner)) == set()  # 첫 바퀴는 적기만
        async with pipe.acquire() as conn:
            await retag.retag(conn, Tally())
        before = await _rows(owner)
        await _add_term(owner, "CON-1", "무관한낱말")
        assert await follow_dictionary(pipe) == 0 and _written(before, await _rows(owner)) == set()
        await _add_term(owner, "CON-2", "시험결재문서")
        assert await follow_dictionary(pipe) == 3
        after = await _rows(owner)
        hits = {"W-1::v1.1::c001", "W-2::v1.1::c001", "LAW-ON::c001"}
        assert _written(before, after) == hits  # 지난 판과 꺼진 법령은 새벽 작업의 몫
        for key in hits:
            assert after[key]["tsv"] == await _expected(owner, "시험법" if key.startswith("LAW") else key[:3], HIT)
        assert all(after[key]["concept_ids"] == ["CON-2"] for key in hits if not key.startswith("LAW"))
        # 허용 부서만 바뀌어도 붙는 용어가 달라짐
        await owner.execute("UPDATE ontology_concept SET allowed_depts = '{HR}', security_level = 'B' WHERE concept_id = 'CON-2'")
        assert await follow_dictionary(pipe) == 2 and not (await _rows(owner))["W-1::v1.1::c001"]["concept_ids"]
        await owner.execute("DELETE FROM ontology_concept")
        assert await follow_dictionary(pipe) == 3
        assert {k: r["tsv"] for k, r in (await _rows(owner)).items()} == {k: r["tsv"] for k, r in before.items()}
    scenario(go)


def test_the_first_round_only_records_even_with_terms_already_there(scenario):
    async def go(db, pipe):
        await _add_term(db.owner, "CON-1", "시험결재문서")
        await _seed_doc(db.owner, "W-1")
        await _seed_law(db.owner, "LAW-ON")
        before = await _rows(db.owner)
        assert await follow_dictionary(pipe) == 0 and _written(before, await _rows(db.owner)) == set()
        saved = await _saved(db.owner)
        assert list(saved["terms"]) == ["CON-1"] and saved["fingerprint"] and not saved["changing"]
    scenario(go)


def test_a_document_published_while_searching_does_not_stop_the_round(scenario, monkeypatch):
    """판을 읽은 뒤 청크를 읽기 전에 새 문서가 커밋됨."""
    async def go(db, pipe):
        await _seed_doc(db.owner, "W-1")
        await follow_dictionary(pipe)
        await _add_term(db.owner, "CON-1", "시험결재문서")
        real, published = retag_chunks.version_index_inputs, []

        async def publish():
            conn = await asyncpg.connect(db.dsn("postgres"))
            await _seed_doc(conn, "W-NEW")
            await conn.close()

        def then_someone_publishes(*args, **kwargs):
            if not published:
                published.append(threading.Thread(target=asyncio.run, args=(publish(),)))
                published[0].start()
                published[0].join()
            return real(*args, **kwargs)
        monkeypatch.setattr(retag_chunks, "version_index_inputs", then_someone_publishes)
        assert await follow_dictionary(pipe) > 0 and published
        assert (await _rows(db.owner))["W-1::v1.1::c001"]["concept_ids"] == ["CON-1"] and not (await _saved(db.owner))["changing"]
    scenario(go)


@pytest.mark.parametrize("turned", ["off", "on"])
def test_a_publish_that_read_the_old_dictionary_is_waited_for(scenario, tokenizer, monkeypatch, turned):
    """CARD-B 의 게시가 사전을 읽고 커밋하기 전에 CARD-SRC 가 닫히거나(off) 다른 워커가 되살려(on) 용어가 바뀜."""
    async def go(db, pipe):
        owner = db.owner
        await prepare(owner)
        vids = await _card_documents(owner)
        await _source_term(owner)

        async def close(doc_id):
            await owner.execute("UPDATE document_version SET effective_to = $2 WHERE version_id = $1", vids[doc_id], PAST)
            async with pipe.acquire() as conn:
                await expiry.expire_due(conn, Tally())
        await close("CARD-B")
        if turned == "on":
            await close("CARD-SRC")
        await follow_dictionary(pipe)
        reached, release = asyncio.Event(), asyncio.Event()

        class Slow(worker.Worker):
            async def _finish(self, *args):
                reached.set()
                await release.wait()
                return await super()._finish(*args)
        async with role_pool(db, "rag_app") as app, asyncio.timeout(60):
            async def reopen(kind, doc_id):
                monkeypatch.setattr(management, "DOC", doc_id)
                await enqueue(owner, app, vids[doc_id], "reactivate", end=END)
                return asyncio.create_task(one(kind(pipe, MemoryOriginalStore(), CountingEmbedder(), tokenizer), pipe))
            held = await reopen(Slow, "CARD-B")
            await reached.wait()
            try:
                if turned == "on":
                    await (await reopen(worker.Worker, "CARD-SRC"))
                else:
                    await close("CARD-SRC")
                round_ = asyncio.create_task(follow_dictionary(pipe))
                while not await owner.fetchval(WAITING):
                    assert not round_.done(), "커밋 앞의 게시를 기다리지 않고 끝남"
                    await asyncio.sleep(0.02)
            finally:
                release.set()
                await held
            await round_
        rows = await _rows(owner)
        assert rows["CARD-B::v1.0::c001"]["concept_ids"] == (["CON-CARD"] if turned == "on" else [])
        for doc_id in ("CARD-B", "CARD-C"):
            source = retag_chunks.tsv_source(doc_id, "제1조", BODIES[doc_id])
            assert rows[f"{doc_id}::v1.0::c001"]["tsv"] == await owner.fetchval("SELECT to_tsvector('simple', $1)::text", source)
    scenario(go)


def test_a_publish_that_never_ends_delays_others_only_up_to_the_limit(scenario, monkeypatch, capsys):
    async def go(db, pipe):
        owner, call = db.owner, caller(db, monkeypatch, capsys)
        await _seed_doc(owner, "W-1")
        await follow_dictionary(pipe)
        assert (await call("retag"))[0] == jobs.OK
        monkeypatch.setattr(dictionary_watch, "LOCK_TIMEOUT", "1s")
        endless, other = [await asyncpg.connect(db.dsn("rag_pipeline")) for _ in range(2)]
        try:
            async with asyncio.timeout(20), endless.transaction():
                await lock_dictionary(endless)
                await _add_term(owner, "CON-1", "시험결재문서")
                round_ = asyncio.create_task(follow_dictionary(pipe))
                while not await owner.fetchval(WAITING):
                    assert not round_.done(), "커밋 앞의 게시를 기다리지 않고 끝남"
                    await asyncio.sleep(0.02)
                began = time.monotonic()
                async with other.transaction():  # 다른 게시
                    await lock_dictionary(other)
                assert time.monotonic() - began < 2
                assert await round_ == 1  # 기다리기를 그만두고 나머지를 함
                assert await follow_dictionary(pipe) == 0 and not (await _saved(owner))["changing"]
        finally:
            await endless.close()
            await other.close()
        # 기다리지 못한 것은 새벽 작업이 모두 다시 봄
        assert await owner.fetchval("SELECT metadata_json->>'fingerprint' FROM pipeline_checkpoint WHERE pipeline_name = 'retag'") == ""
    scenario(go)


def test_a_new_tokenizer_version_is_left_to_the_nightly_job(scenario, monkeypatch):
    async def go(db, pipe):
        await _seed_doc(db.owner, "W-1")
        await _add_term(db.owner, "CON-1", "시험결재문서")
        await follow_dictionary(pipe)
        before, first = await _rows(db.owner), await _saved(db.owner)
        monkeypatch.setattr("rag_pipeline.index_dictionary.tokenizer_version", lambda: "next")
        assert await follow_dictionary(pipe) == 0 and _written(before, await _rows(db.owner)) == set()
        second = await _saved(db.owner)
        assert second["fingerprint"] != first["fingerprint"] and second["terms"] == first["terms"]
    scenario(go)


def test_one_of_many_workers_does_the_round(scenario, monkeypatch):
    async def go(db, pipe):
        for i in range(3):
            await _seed_doc(db.owner, f"W-{i}")
        await follow_dictionary(pipe)
        async with pipe.acquire() as conn:
            await retag.retag(conn, Tally())
        await _add_term(db.owner, "CON-1", "시험결재문서")
        real, seen = dictionary_watch.retag_one, []

        async def counted(conn, dictionary, stage, row):
            seen.append(row["id"])
            return await real(conn, dictionary, stage, row)
        monkeypatch.setattr(dictionary_watch, "retag_one", counted)
        assert sorted(await asyncio.gather(*(follow_dictionary(pipe) for _ in range(3)))) == [0, 0, 3]
        assert len(seen) == len(set(seen)) == 3
    scenario(go)


@pytest.mark.parametrize("stopped_by", ["death", "dictionary"])
def test_a_round_cut_short_is_finished_later_even_if_the_old_dictionary_comes_back(scenario, monkeypatch, stopped_by):
    """절반만 새 용어로 고친 뒤 용어를 되물리면 지문은 처음과 같음. 고친 절반도 되돌아와야 함."""
    async def go(db, pipe):
        owner = db.owner
        for i in range(4):
            await _seed_doc(owner, f"W-{i}")
        await follow_dictionary(pipe)
        async with pipe.acquire() as conn:
            await retag.retag(conn, Tally())
        plain, first = await _rows(owner), await _saved(owner)
        await _add_term(owner, "CON-1", "시험결재문서")
        real, seen = dictionary_watch.retag_one, []

        async def cut_short(conn, dictionary, stage, row):
            seen.append(row["id"])
            if len(seen) == 3:
                if stopped_by == "death":
                    raise asyncio.CancelledError
                await owner.execute("UPDATE ontology_concept SET status = 'revoked' WHERE concept_id = 'CON-1'")
            return await real(conn, dictionary, stage, row)
        monkeypatch.setattr(dictionary_watch, "retag_one", cut_short)
        if stopped_by == "death":
            with pytest.raises(asyncio.CancelledError):
                await follow_dictionary(pipe)
            await owner.execute("UPDATE ontology_concept SET status = 'revoked' WHERE concept_id = 'CON-1'")
        else:
            assert await follow_dictionary(pipe) == 0
        monkeypatch.setattr(dictionary_watch, "retag_one", real)
        half = await _saved(owner)
        assert len(_written(plain, await _rows(owner))) == 2 and half["terms"] == first["terms"] and half["changing"]
        assert await follow_dictionary(pipe) == 2
        assert {k: (r["tsv"], r["concept_ids"]) for k, r in (await _rows(owner)).items()} == {k: (r["tsv"], r["concept_ids"]) for k, r in plain.items()}
        assert await _saved(owner) == first and await follow_dictionary(pipe) == 0
    scenario(go)


def test_a_version_that_cannot_be_written_is_left_to_the_nightly_job(scenario, monkeypatch, capsys):
    """용어를 더했다가 그날 회수하면 새벽 작업에게는 사전이 어제와 같음. 그래도 되돌리지 못한 판을 다시 봐야 함."""
    async def go(db, pipe):
        owner, call = db.owner, caller(db, monkeypatch, capsys)
        for doc_id in ("W-HELD", "W-NEXT", "W-STOP"):
            await _seed_doc(owner, doc_id)
        await follow_dictionary(pipe)
        assert (await call("retag"))[0] == jobs.OK
        await owner.execute("SET session_replication_role = replica; UPDATE document SET updated_at = now() - interval '9 days';"
                            " SET session_replication_role = DEFAULT")
        plain = await _rows(owner)
        await _add_term(owner, "CON-1", "시험결재문서")
        assert await follow_dictionary(pipe) == 3
        await owner.execute("""
            CREATE FUNCTION stop_1() RETURNS trigger LANGUAGE plpgsql AS $f$ BEGIN RAISE EXCEPTION 'stop'; END $f$;
            CREATE TRIGGER stop_1 BEFORE UPDATE ON chunk FOR EACH ROW WHEN (NEW.doc_id = 'W-STOP') EXECUTE FUNCTION stop_1()""")
        await owner.execute("UPDATE ontology_concept SET status = 'revoked' WHERE concept_id = 'CON-1'")
        monkeypatch.setattr(dictionary_watch, "LOCK_TIMEOUT", "300ms")
        other = await asyncpg.connect(db.dsn("postgres"))
        try:
            async with asyncio.timeout(20), other.transaction():
                await other.execute("SELECT 1 FROM document WHERE doc_id = 'W-HELD' FOR UPDATE")
                assert await follow_dictionary(pipe) == 1
        finally:
            await other.close()
        assert await pipe.fetchval("SHOW lock_timeout") == "0"  # 풀의 다른 작업에는 남지 않음
        assert await follow_dictionary(pipe) == 0 and not (await _saved(owner))["changing"]  # 주기마다 되풀이하지 않음
        await owner.execute("DROP TRIGGER stop_1 ON chunk")
        assert (await call("retag"))[0] == jobs.OK
        assert {k: (r["tsv"], r["concept_ids"]) for k, r in (await _rows(owner)).items()} == {k: (r["tsv"], r["concept_ids"]) for k, r in plain.items()}
    scenario(go)


def test_another_task_loading_its_dictionary_in_between_does_not_leak_into_the_chunks(scenario, monkeypatch):
    async def go(db, pipe):
        owner = db.owner
        await _seed_doc(owner, "W-1")
        await _seed_law(owner, "LAW-ON")
        await follow_dictionary(pipe)
        await _add_term(owner, "CON-1", "시험결재문서")
        real = retag_chunks.dictionary_fingerprint

        def and_someone_loads(rows):
            load_dictionary([], "다른 작업의 사전")
            return real(rows)
        monkeypatch.setattr(retag_chunks, "dictionary_fingerprint", and_someone_loads)
        assert await follow_dictionary(pipe) > 0
        rows = await _rows(owner)
        assert rows["W-1::v1.1::c001"]["tsv"] == await _expected(owner, "W-1", HIT)
        assert rows["LAW-ON::c001"]["tsv"] == await _expected(owner, "시험법", HIT)
        assert rows["W-1::v1.1::c001"]["concept_ids"] == ["CON-1"]
    scenario(go)


def test_the_worker_loop_survives_a_failed_round(monkeypatch):
    rounds = []

    async def follow(pool):
        rounds.append(pool)
        if len(rounds) == 1:
            raise OSError("끊김")

    async def go():
        monkeypatch.setattr(dictionary_watch, "PERIOD_S", 0.01)
        monkeypatch.setattr(dictionary_watch, "follow_dictionary", follow)
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.5):
                await dictionary_watch.watch_dictionary("pool")
        assert len(rounds) > 2
    asyncio.run(go())


def test_everything_that_touches_the_dictionary_at_once(scenario, tokenizer, monkeypatch):
    """따라가기 둘 · 용어 수정(관리 API) · 팩 설치 · 자동 종료 · 되살리기 · 새벽 재표시를 함께 돌림: 교착 없이, 끝나면 모든 청크가 지금 사전과 맞음."""
    async def go(db, pipe):
        owner = db.owner
        await prepare(owner)
        await apply_increment(owner, "20261209_01_review_task_update_grant")
        await apply_increment(owner, "20261221_01_rag_app_feedback_ontology_update")
        await ontology_admin._seed(owner)
        await owner.execute("DELETE FROM ontology_concept")
        vids = await _card_documents(owner)
        for i in range(6):
            await _seed_doc(owner, f"W-{i}")
        await _seed_law(owner, "LAW-ON")
        await _source_term(owner)
        monkeypatch.setattr(management, "DOC", "CARD-SRC")
        task = worker.Worker(pipe, MemoryOriginalStore(), CountingEmbedder(), tokenizer)
        base = dict(await owner.fetchrow(f"SELECT {', '.join(pack_ontology.CONCEPT)} FROM ontology_concept")) | {"source_doc_id": None}
        busy, nightly = [True], Tally()

        async def follower(pool):
            while busy[0]:
                await follow_dictionary(pool)
                await asyncio.sleep(0.05)

        async def edits(client):
            for i, term in enumerate(("시험결재문서", "연차")):
                made = await client.post(CONCEPTS, json={"concept_id": f"CON-E{i}", "canonical_term": term, "description": "d"})
                assert made.status_code == 201, made.text
                await asyncio.sleep(0.3)
            assert (await client.post(f"{CONCEPTS}/CON-E1/revoke", json={})).status_code == 200

        async def install(conn):
            for i, term in enumerate(("한도", "부서장")):
                async with conn.transaction():
                    await lock_dictionary(conn, shared=False)
                    await pack_ontology.write_ontology(conn, [base | {"concept_id": f"CON-P{i}", "canonical_term": term, "dict_version": f"v9.{i}"}])
                await asyncio.sleep(0.2)

        async def close_and_reopen(app, conn):
            side = await asyncpg.connect(db.dsn("postgres"))
            for _ in range(3):
                await side.execute("UPDATE document_version SET effective_to = $2 WHERE version_id = $1", vids["CARD-SRC"], PAST)
                await expiry.expire_due(conn, nightly)
                await enqueue(side, app, vids["CARD-SRC"], "reactivate", end=END)
                await one(task, pipe)
            await side.close()

        async def dawn(conn):
            for _ in range(3):
                await retag.retag(conn, nightly)
                await asyncio.sleep(0.1)
        conns = [await asyncpg.connect(db.dsn("rag_pipeline")) for _ in range(3)]
        try:
            async with asyncio.timeout(100), role_pool(db, "rag_app") as app, role_pool(db, "rag_pipeline") as second, \
                    http(ontology_admin._make_app(app)) as client:
                followers = [asyncio.create_task(follower(p)) for p in (pipe, second)]
                await asyncio.gather(edits(client), install(conns[0]), close_and_reopen(app, conns[1]), dawn(conns[2]))
                busy[0] = False
                await asyncio.gather(*followers)
                while (await _saved(owner))["fingerprint"] != dictionary_fingerprint(await index_concepts(owner)):
                    await follow_dictionary(pipe)
        finally:
            for conn in conns:
                await conn.close()
        assert nightly.failed == 0
        assert await owner.fetchval("SELECT deadlocks FROM pg_stat_database WHERE datname = current_database()") == 0
        dictionary = await IndexDictionary.load(owner)
        present = await owner.fetch("SELECT chunk_id, doc_id, section_path, content, tsv::text AS tsv, concept_ids FROM chunk")
        assert len(present) == 4 + 12
        for row in present:
            source = retag_chunks.tsv_source(row["doc_id"], row["section_path"], row["content"])
            assert row["tsv"] == await owner.fetchval("SELECT to_tsvector('simple', $1)::text", source), row["chunk_id"]
            level, depts = await owner.fetchrow("SELECT security_level, allowed_depts FROM document WHERE doc_id = $1", row["doc_id"])
            assert row["concept_ids"] == dictionary.concepts(source, "base", depts, level), row["chunk_id"]
    scenario(go)
