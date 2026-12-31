"""지식 팩 설치(실제 PG, `rag_pipeline` 권한): 문서 · 용어 · 관계, 이어서 넣기, 회사가 이미 가진 것, 먼저 필요한 팩."""
import asyncio
import hashlib
import json
import uuid
from contextlib import asynccontextmanager
from datetime import date
from types import SimpleNamespace

import asyncpg
import pytest
from company_rules import MANAGER_PUBLISHES
from fakes_pack import add_vectors, concept, document, law, write_pack
from integration_common import fake_vec, intake_basis, keep_process_dictionary
from jobs_common import caller
from law_common import CountingEmbedder
from storage_fakes import MemoryOriginalStore
from test_api_rate_limits import FIN, isolated_db, role_pool
from test_law_pack import OtherModel
from test_law_sync import TOKENIZER
from test_pipeline_worker import run_all

from rag_pipeline.index_dictionary import IndexDictionary
from rag_pipeline.intake_store import Job, PgIntake, Reservation
from rag_pipeline.pack_checkpoint import checkpoint_name
from rag_pipeline.pack_database import InstallError
from rag_pipeline.pack_departments import map_departments
from rag_pipeline.pack_input import load_pack
from rag_pipeline.pack_store import apply_from_env, apply_pack
from rag_pipeline.worker import Worker
from rag_shared.tokenize import tsv_source

__all__ = ["keep_process_dictionary"]
COUNTS = "SELECT (SELECT count(*) FROM document) AS documents, (SELECT count(*) FROM chunk) AS chunks, (SELECT count(*) FROM ontology_concept) AS terms"
EDGES = ("SELECT relation_type, subject_key, object_key, source_doc_id FROM knowledge_assertion WHERE is_active AND status = 'approved'"
         " ORDER BY 1, 2, 3, 4")
A, B, C, D = (f"STD-FIN-90{n}" for n in range(1, 5))
FORMS = [document(A, step_next=[B]), document(B, body="## 제2조\n묶음검증표식 을 적습니다.", step_prev=[A], step_next=[C]),
         document(C, body="## 제3조\n셋째 서식", doc_version="v1.1", step_prev=[B]), document(D, body="## 제4조\n넷째 서식 묶음검증표식")]
TERMS = [concept("KP-1", "묶음검증표식", source_doc_id=B, related_doc_ids=[C]), concept("KP-2", "묶음하위표식", parent_concept_id="KP-1")]


@asynccontextmanager
async def database():
    async with isolated_db() as db:
        await db.owner.execute("UPDATE ontology_relation_type SET domain_concept_id = NULL, range_concept_id = NULL;"
                               " DELETE FROM ontology_concept; DELETE FROM pipeline_checkpoint; DELETE FROM data_sync_log")
        conn = await asyncpg.connect(db.dsn("rag_pipeline"), server_settings={"timezone": "Asia/Seoul"})
        try:
            yield SimpleNamespace(db=db, owner=db.owner, conn=conn, name=db.name)
        finally:
            await conn.close()


def read(root, *, pack_id="common", kind="knowledge", requires=None, **parts):
    write_pack(root, kind, pack_id, **parts)
    if requires:
        manifest = json.loads((root / "manifest.json").read_text())
        (root / "manifest.json").write_text(json.dumps(manifest | {"requires": requires}))
    return load_pack(root, tokenizer=TOKENIZER)


async def install(bench, pack, embedder=None):
    embedder = embedder or CountingEmbedder()
    return await apply_pack(bench.conn, pack, bench.name, embedder_factory=lambda: embedder)


async def state(bench, pack):
    saved = await bench.owner.fetchval("SELECT metadata_json FROM pipeline_checkpoint WHERE pipeline_name = $1", checkpoint_name(pack))
    return saved and json.loads(saved)


async def counts(bench):
    return tuple(await bench.owner.fetchrow(COUNTS))


async def edges(bench):
    return [tuple(r) for r in await bench.owner.fetch(EDGES)]


def go(check):
    async def run():
        async with database() as bench:
            await check(bench)
    asyncio.run(run())


def test_documents_terms_and_steps_go_in_and_a_second_run_changes_nothing(tmp_path):
    pack = read(tmp_path, concepts=TERMS, docs=FORMS)

    async def check(bench):
        embedder = CountingEmbedder()
        await bench.owner.execute("INSERT INTO pipeline_checkpoint (pipeline_name, metadata_json) VALUES ('retag', '{\"fingerprint\": \"old\"}')")
        done = await install(bench, pack, embedder)
        assert (done["status"], done["changed_count"], done["retagged_chunks"], done["skipped_terms"]) == ("installed", 10, 2, 0)
        assert "skipped_documents" not in done and len(embedder.texts) == 4 and await counts(bench) == (4, 4, 2)
        assert await edges(bench) == [("precedes", A, B, A), ("precedes", A, B, B), ("precedes", B, C, B), ("precedes", B, C, C)]
        rows = await bench.owner.fetch("""
            SELECT d.doc_id, v.doc_version, v.version_status, v.content_hash, v.version_id::text, v.source_intake_id, v.uploaded_by, v.chunk_archive_uri,
                   v.effective_from = (now() AT TIME ZONE 'Asia/Seoul')::date AS today, c.concept_ids, c.applied_dict_version, c.tsv::text, c.section_path, c.content, d.title
            FROM document d JOIN document_version v ON v.version_id = d.current_version_id JOIN chunk c USING (version_id) ORDER BY 1""")
        assert [(r["doc_id"], r["doc_version"], r["content_hash"], r["version_id"]) for r in rows] == [
            (row["doc_id"], row["doc_version"], row["content_hash"], row["version_id"]) for row, _ in FORMS]
        assert {(r["version_status"], r["source_intake_id"], r["uploaded_by"], r["chunk_archive_uri"], r["today"]) for r in rows} == {
            ("active", None, None, None, True)}
        assert [r["concept_ids"] for r in rows] == [[], ["KP-1"], [], ["KP-1"]] and rows[1]["applied_dict_version"] == "v-test"
        await IndexDictionary.load(bench.owner)  # 용어를 다 넣은 뒤의 사전으로 만든 색인과 같음
        for r in rows:
            assert r["tsv"] == await bench.owner.fetchval("SELECT to_tsvector('simple', $1)::text", tsv_source(r["title"], r["section_path"], r["content"]))
        before = await bench.owner.fetch("SELECT * FROM document ORDER BY 1"), await state(bench, pack)
        assert (await install(bench, pack, None))["status"] == "skipped"
        assert before == (await bench.owner.fetch("SELECT * FROM document ORDER BY 1"), await state(bench, pack))
        assert await bench.owner.fetchval("SELECT count(*) FROM auth_audit_log") == 0
        assert await bench.owner.fetchval("SELECT metadata_json->>'fingerprint' FROM pipeline_checkpoint WHERE pipeline_name = 'retag'") == ""
    go(check)


def test_a_document_waits_for_an_upload_that_is_taking_its_number(tmp_path):
    pack = read(tmp_path, docs=[document(A)])

    async def check(bench):
        async with bench.owner.transaction():
            await bench.owner.execute("SELECT pg_advisory_xact_lock(5, hashtext($1))", A)  # 업로드 예약이 번호를 정하는 동안 쥐는 잠금
            task = asyncio.create_task(install(bench, pack))
            async with asyncio.timeout(10):
                while not await bench.owner.fetchval("SELECT EXISTS (SELECT FROM pg_locks WHERE pid = $1 AND locktype = 'advisory' AND classid = 5 AND NOT granted)",
                                                     bench.conn.get_server_pid()):
                    assert not task.done()
                    await asyncio.sleep(.02)
            await company_document(bench, A)
        done = await asyncio.wait_for(task, 10)
        assert (done["changed_count"], done["other_documents"]) == (0, [A]) and await counts(bench) == (1, 0, 0)
    go(check)


def test_a_parent_skipped_by_the_common_pack_leaves_the_domain_term_without_one(tmp_path):
    common = read(tmp_path / "common", concepts=TERMS)
    domain = read(tmp_path / "domain", pack_id="it", requires=["common"], concepts=[concept("KP-IT", "묶음업종표식", knowledge_pack="it_service", parent_concept_id="KP-1")])

    async def check(bench):
        await bench.owner.execute("INSERT INTO ontology_concept (concept_id, dict_version, canonical_term, description, allowed_depts, security_level)"
                                  " VALUES ('COMPANY-1', 'v-test', '묶음 검증표식', '회사가 더한 용어', '{ALL_EMP}', 'C')")
        assert (await install(bench, common))["overlapping_terms"] == ["KP-1"]
        assert (await install(bench, domain))["changed_count"] == 1
        assert await bench.owner.fetchval("SELECT parent_concept_id FROM ontology_concept WHERE concept_id = 'KP-IT'") is None
    go(check)


def test_a_pack_document_equals_the_uploaded_one(tmp_path):
    """판 번호가 v1.0 이고 정제가 바꾸지 않는 문서는 업로드로 넣은 것과 판 · 해시 · 청크 · 관계가 같음."""
    form = document(A, body="## 제1조 (목적)\n외주 대금 정산 절차를 정한다.\n\n## 제2조 (기한)\n대금은 검수 후 30일 안에 정산한다.", step_next=[A.replace("1", "7")])
    pack, text = read(tmp_path, docs=[form, document(A.replace("1", "7"))]), form[0]["markdown"]
    parts = ("SELECT doc_id, title, doc_type, source_tier, knowledge_pack, dept_owner, security_level, allowed_depts, classification_method, sync_quarter,"
             " is_admin_review_needed, review_reason, current_version_id FROM document WHERE doc_id = $1",
             "SELECT version_id, doc_version, raw_markdown, content_hash, version_status, effective_from, effective_to, source_org, source_url,"
             " pii_masked_count, source_origin, sync_quarter FROM document_version WHERE doc_id = $1",
             "SELECT chunk_id, version_id, chunk_index, section_path, content, tsv::text, embedding::text, concept_ids, applied_dict_version FROM chunk"
             " WHERE doc_id = $1 ORDER BY 1",
             "SELECT relation_type, subject_key, object_key, evidence_version_id, security_level, allowed_depts, source_type, status FROM knowledge_assertion"
             " WHERE source_doc_id = $1")

    async def rows(bench):
        return [await bench.owner.fetch(sql, A) for sql in parts]

    async def uploaded():
        async with database() as bench, role_pool(bench.db, "rag_pipeline", max_size=3) as pool:
            await bench.owner.execute(
                "INSERT INTO system_setting (setting_key, setting_value) VALUES ('upload_review_permissions', $1::jsonb)"
                " ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value",
                MANAGER_PUBLISHES.model_dump_json(),
            )
            await upload(pool, store := MemoryOriginalStore(), text, A)
            assert await run_all(pool, Worker(pool, store, CountingEmbedder(), TOKENIZER)) == 1
            return await rows(bench)

    async def packed():
        async with database() as bench:
            assert (await install(bench, pack))["changed_count"] == 5
            return await rows(bench)

    from_upload, from_pack = asyncio.run(uploaded()), asyncio.run(packed())
    assert from_upload == from_pack and [len(r) for r in from_pack] == [1, 1, 2, 1]


async def upload(pool, store, text, doc_id):
    data, intake = text.encode(), PgIntake(pool)
    job = Job(str(uuid.uuid4()), str(FIN), doc_id, None, None, hashlib.sha256(data).hexdigest(), str(uuid.uuid4()), trace_id="kp")
    basis = await intake_basis(pool, job.uploader, doc_id)
    async with intake.upload_session(job.job_id) as session:
        await session.reserve(job.job_id, doc_id, uploader=job.uploader, new_doc=True, trace_id="kp",
                              reservation=Reservation(job.intake_id, "standard_template", [], **basis))
        await session.prepare_put(job.job_id, job.sha256, len(data))
        ref = store.put(doc_id, data, intake_id=job.intake_id, uploaded_by=job.uploader)
        job.object_uri, job.object_version = ref.uri, ref.version_id
        await session.record_intake(job, source_type="standard_template", detail={}, ip=None)


FAIL = """
CREATE FUNCTION kp_fail() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN IF NEW.doc_id = '%s' THEN RAISE EXCEPTION 'synthetic'; END IF; RETURN NEW; END $$;
CREATE TRIGGER kp_fail BEFORE INSERT ON document_version FOR EACH ROW EXECUTE FUNCTION kp_fail();
"""


def test_an_interrupted_install_continues_and_counts_only_what_was_there_before(tmp_path):
    pack = read(tmp_path, concepts=TERMS, docs=FORMS)

    async def check(bench):
        await bench.owner.execute(FAIL % A)  # 차례: D(가장 큰 번호), C, B(용어가 가리킴) → 용어 → A
        with pytest.raises(asyncpg.RaiseError):
            await install(bench, pack)
        saved = await state(bench, pack)
        assert (saved["completed"], saved["changed_count"], saved["status"]) == (4, 8, "installing") and await counts(bench) == (3, 3, 2)
        assert await bench.owner.fetchval("SELECT count(*) FROM data_sync_log") == 0
        await bench.owner.execute("DROP TRIGGER kp_fail ON document_version")
        embedder = CountingEmbedder()
        done = await install(bench, pack, embedder)
        assert (done["status"], done["changed_count"], len(embedder.texts)) == ("installed", 10, 1) and "skipped_documents" not in done
        assert await counts(bench) == (4, 4, 2)
    go(check)


def test_the_vector_source_stays_the_same_when_an_install_continues(tmp_path):
    root = write_pack(tmp_path, "knowledge", "common", docs=FORMS)
    add_vectors(root, "chunks.jsonl", [fake_vec(chunk["embed_text"]) for _, chunks in FORMS for chunk in chunks])
    pack = load_pack(root, tokenizer=TOKENIZER)

    async def check(bench):
        await bench.owner.execute(FAIL % A)
        with pytest.raises(asyncpg.RaiseError):
            await install(bench, pack, OtherModel())  # 다른 모델의 서버라 새로 계산
        await bench.owner.execute("DROP TRIGGER kp_fail ON document_version")
        with pytest.raises(InstallError, match="began with vectors from 'computed'"):
            await apply_pack(bench.conn, pack, bench.name)
        await install(bench, pack, OtherModel())
        assert await counts(bench) == (4, 4, 0)
        await bench.owner.execute("DELETE FROM knowledge_assertion; DELETE FROM document; DELETE FROM pipeline_checkpoint; DELETE FROM data_sync_log")
        done = await apply_pack(bench.conn, pack, bench.name)
        assert done["vectors"] == "pack (not compared: no embedding server)" and (await state(bench, pack))["vectors"] == "pack"
    go(check)


def test_the_vector_source_can_change_while_nothing_is_installed(tmp_path):
    root = write_pack(tmp_path, "knowledge", "common", docs=FORMS)
    add_vectors(root, "chunks.jsonl", [fake_vec(chunk["embed_text"]) for _, chunks in FORMS for chunk in chunks])
    pack = load_pack(root, tokenizer=TOKENIZER)

    async def check(bench):
        await bench.owner.execute(FAIL % D)  # 첫 단위
        with pytest.raises(asyncpg.RaiseError):
            await install(bench, pack, OtherModel())
        saved = await state(bench, pack)
        assert (saved["changed_count"], saved["vectors"]) == (0, "computed")
        await bench.owner.execute("DROP TRIGGER kp_fail ON document_version")
        done = await apply_pack(bench.conn, pack, bench.name)
        assert (done["status"], done["vectors"]) == ("installed", "pack (not compared: no embedding server)")
        assert (await state(bench, pack))["vectors"] == "pack"
    go(check)


def test_a_pack_waits_for_the_pack_it_requires(tmp_path):
    common = read(tmp_path / "common", concepts=TERMS, docs=FORMS)
    domain = read(tmp_path / "domain", pack_id="it", requires=["common"], docs=[document("STD-OPS-901", knowledge_pack="it_service")],
                  concepts=[concept("KP-IT", "묶음업종표식", knowledge_pack="it_service", parent_concept_id="KP-1", related_doc_ids=[D], source_doc_id="STD-OPS-901")])
    laws = read(tmp_path / "law", pack_id="law", kind="law", laws=[law("LAW-API-KP")])

    async def check(bench):
        with pytest.raises(InstallError, match="install these packs first: common"):
            await install(bench, domain)
        assert await counts(bench) == (0, 0, 0) and await state(bench, domain) is None
        await bench.owner.execute("INSERT INTO pipeline_checkpoint (pipeline_name, metadata_json) VALUES ('external-pack:old', $1);", json.dumps(
            {"pack_id": "old-terms", "version": "1", "kind": "ontology", "sha256": "0" * 64, "status": "complete", "completed": ["ontology"], "changed_count": 1,
             "dictionary_version": "v-test", "dictionary_sha256": "1" * 64}))  # 옛 종류로 설치한 기록
        await bench.owner.execute("INSERT INTO data_sync_log (sync_kind, source_key, sync_version, file_hash, changed_count, status)"
                                  " VALUES ('pack_install', 'old-terms', '1', $1, 1, 'installed')", "0" * 64)
        for pack, rows in ((common, 10), (laws, 2), (domain, 3)):
            assert (await install(bench, pack))["changed_count"] == rows
        assert await bench.owner.fetchval("SELECT parent_concept_id FROM ontology_concept WHERE concept_id = 'KP-IT'") == "KP-1"
    go(check)


async def company_document(bench, doc_id, text="## 우리 회사의 다른 글"):
    """업로드로 들어온 회사 문서. 이미 있는 문서면 새 판."""
    await bench.owner.execute("INSERT INTO document (doc_id, title, doc_type, source_tier, knowledge_pack, dept_owner) VALUES ($1, '회사 문서',"
                              " 'standard_template', 2, 'base', 'FIN') ON CONFLICT DO NOTHING", doc_id)
    intake = await bench.owner.fetchval("INSERT INTO document_intake (doc_lineage_key, source_type, object_uri, file_hash)"
                                        " VALUES ($1, 'standard_template', $2, $3) RETURNING intake_id", doc_id, f"s3://raw/{doc_id}", "a" * 64)
    vid = await bench.owner.fetchval("INSERT INTO document_version (doc_id, doc_version, raw_markdown, content_hash, version_status, effective_from, source_intake_id)"
                                     " VALUES ($1, 'v8.0', $2, $3, 'active', '2026-01-01', $4) RETURNING version_id", doc_id, text, "a" * 64, intake)
    await bench.owner.execute("UPDATE document SET current_version_id = $2 WHERE doc_id = $1", doc_id, vid)


def test_a_company_document_with_the_same_number_is_left_alone_and_never_linked(tmp_path):
    common = read(tmp_path / "common", concepts=TERMS, docs=FORMS)
    domain = read(tmp_path / "domain", pack_id="it", requires=["common"],
                  concepts=[concept("KP-IT", "묶음업종표식", knowledge_pack="it_service", related_doc_ids=[B, D])])

    async def check(bench):
        await company_document(bench, B)
        done = await install(bench, common)
        assert (done["skipped_documents"], done["other_documents"], done["changed_count"]) == (1, [B], 8)
        assert await edges(bench) == [] and await bench.owner.fetchval("SELECT title FROM document WHERE doc_id = $1", B) == "회사 문서"
        head = await bench.owner.fetchval("SELECT raw_markdown FROM document_version WHERE doc_id = $1", A)
        assert B not in head
        term = await bench.owner.fetchrow("SELECT source_doc_id, related_doc_ids FROM ontology_concept WHERE concept_id = 'KP-1'")
        assert tuple(term) == (None, [C])
        await install(bench, domain)  # 다른 문서인지는 먼저 설치한 팩의 기록으로 앎
        assert await bench.owner.fetchval("SELECT related_doc_ids FROM ontology_concept WHERE concept_id = 'KP-IT'") == [D]
    go(check)


def test_a_document_the_company_already_revised_counts_as_the_pack_document(tmp_path):
    pack = read(tmp_path / "one", docs=FORMS)
    again = read(tmp_path / "two", pack_id="more", docs=[*FORMS, document("STD-FIN-905", step_prev=[B])])

    async def check(bench):
        await install(bench, pack)
        vid = await bench.owner.fetchval("INSERT INTO document_version (doc_id, doc_version, raw_markdown, content_hash, version_status, effective_from)"
                                         " VALUES ($1, 'v9.0', '회사가 고친 글', $2, 'active', '2026-01-01') RETURNING version_id", B, "b" * 64)
        await bench.owner.execute("UPDATE document SET current_version_id = $2, title = '고친 제목' WHERE doc_id = $1", B, vid)
        done = await install(bench, again)
        assert (done["skipped_documents"], done["changed_count"]) == (4, 2) and "other_documents" not in done
        assert await bench.owner.fetchval("SELECT title FROM document WHERE doc_id = $1", B) == "고친 제목"
        assert ("precedes", B, "STD-FIN-905", "STD-FIN-905") in await edges(bench)
    go(check)


def _older(doc_id, **meta):
    return document(doc_id, body="## 제9조\n고치기 전의 글", **meta)


SEEDED = [_older(A, step_next=[B]), FORMS[1], _older(C, step_prev=[B]), _older(D, step_prev=[C])]  # B 는 팩의 글과 같은 판


def test_links_that_were_there_before_the_install_stay(tmp_path):
    """개발용 스크립트처럼 접수 기록 없이 옛 글을 넣어 둔 DB. 회사가 새 판을 올린 C 도 우리 문서이고, 업로드로만 들어온 A 는 회사의 다른 문서.
    있던 연결은 그쪽 것도 그대로."""
    seeded = read(tmp_path / "seeded", docs=SEEDED)
    pack = read(tmp_path / "pack", concepts=TERMS, docs=[*FORMS, document("STD-FIN-905", step_prev=[B, C])])

    async def check(bench):
        await install(bench, seeded)
        await bench.owner.execute("DELETE FROM pipeline_checkpoint; DELETE FROM data_sync_log")
        await company_document(bench, C)
        await bench.owner.execute("WITH i AS (INSERT INTO document_intake (doc_lineage_key, source_type, object_uri, file_hash)"
                                  " VALUES ('STD-FIN-901', 'standard_template', 's3://raw/a', 'a') RETURNING intake_id)"
                                  " UPDATE document_version SET source_intake_id = i.intake_id FROM i WHERE doc_id = 'STD-FIN-901'")
        before = await edges(bench)
        done = await install(bench, pack)
        assert (done["skipped_documents"], done["other_documents"], done["changed_count"]) == (4, [A], 4) and "revoked_links" not in done
        assert len(before) == 4 and await edges(bench) == sorted([*before, *(("precedes", i, "STD-FIN-905", "STD-FIN-905") for i in (B, C))])
        term = await bench.owner.fetchrow("SELECT source_doc_id, related_doc_ids FROM ontology_concept WHERE concept_id = 'KP-1'")
        assert tuple(term) == (B, [C])
    go(check)


def test_a_revision_uploaded_during_the_install_keeps_the_links_of_our_document(tmp_path):
    """옛 글이 든 DB 에 넣는 도중(차례: D, B, A) 회사가 우리 문서 A 의 새 판을 올림."""
    last = document(D, step_prev=[A])
    seeded = read(tmp_path / "seeded", docs=[_older(A), last])
    pack = read(tmp_path / "pack", docs=[document(A), document(B), last])

    async def check(bench):
        await install(bench, seeded)
        await bench.owner.execute("DELETE FROM pipeline_checkpoint; DELETE FROM data_sync_log")
        before = await edges(bench)
        await bench.owner.execute(FAIL % B)
        with pytest.raises(asyncpg.RaiseError):
            await install(bench, pack)
        assert (await state(bench, pack))["completed"] == 1
        await bench.owner.execute("DROP TRIGGER kp_fail ON document_version")
        await company_document(bench, A)
        done = await install(bench, pack)
        assert before == [("precedes", A, D, D)] == await edges(bench) and not {"other_documents", "revoked_links"} & done.keys()
    go(check)


def test_a_new_edition_of_a_pack_with_corrected_text_turns_nothing_off(tmp_path):
    first = read(tmp_path / "first", docs=FORMS)
    fixed = read(tmp_path / "fixed", pack_id="common-2", docs=[FORMS[0], document(B, body="## 제2조\n고친 글", step_prev=[A], step_next=[C]), *FORMS[2:]])

    async def check(bench):
        await install(bench, first)
        before = await edges(bench)
        done = await install(bench, fixed)
        assert (done["status"], done["skipped_documents"]) == ("skipped", 4) and not {"other_documents", "revoked_links"} & done.keys()
        assert len(before) == 4 and await edges(bench) == before
    go(check)


CHANGES = {"A급": "UPDATE document SET security_level = 'A', allowed_depts = '{FIN}' WHERE doc_id = $1",
           "좁힘": "UPDATE document SET security_level = 'B', allowed_depts = '{FIN}' WHERE doc_id = $1",
           "내림": "UPDATE document SET current_version_id = NULL WHERE doc_id = $1",
           "좁히고 내림": "UPDATE document SET security_level = 'B', allowed_depts = '{FIN}', current_version_id = NULL WHERE doc_id = $1"}


@pytest.mark.parametrize("change", CHANGES)
def test_terms_look_the_same_whether_the_company_or_the_pack_came_first(tmp_path, change):
    docs = read(tmp_path / "docs", docs=FORMS)
    terms = read(tmp_path / "terms", pack_id="terms", concepts=[
        concept("KP-ALL", "모두표식", source_doc_id=B), concept("KP-HR", "인사표식", source_doc_id=B, security_level="B", allowed_depts=["HR"])])
    look = "SELECT concept_id, is_active, security_level, allowed_depts, source_doc_id FROM ontology_concept ORDER BY 1"

    async def after(*steps):
        """차례대로 한 뒤의 용어와, 문서를 인사 · 재무만 보게 다시 연 뒤의 용어."""
        async with database() as bench:
            await install(bench, docs)
            version, done = await bench.owner.fetchval("SELECT current_version_id FROM document WHERE doc_id = $1", B), {}
            for step in steps:
                if step == "pack":
                    done = await install(bench, terms)
                else:
                    await bench.owner.execute(CHANGES[change], B)
            changed = [tuple(r) for r in await bench.owner.fetch(look)]
            await bench.owner.execute("UPDATE document SET current_version_id = $2, security_level = 'B', allowed_depts = '{HR,FIN}' WHERE doc_id = $1", B, version)
            return changed, [tuple(r) for r in await bench.owner.fetch(look)], done.get("restricted_terms")

    async def check():
        company_first, pack_first = await after("company", "pack"), await after("pack", "company")
        assert company_first[:2] == pack_first[:2] and (company_first[2], pack_first[2]) == (2, None)
        assert [r[1:4] for r in company_first[0]] == ([(True, "B", ["FIN"])] * 2 if change == "좁힘" else [(False, "C", ["ALL_EMP"]), (False, "B", ["HR"])])
        assert all(r[4] == B for r in company_first[0])
    asyncio.run(check())


def test_a_term_follows_a_source_the_company_changed_while_the_install_was_stopped(tmp_path, monkeypatch, capsys):
    """끊긴 사이 회사가 출처 문서를 내림 · 부서로 좁힘. 기간만 끝난 문서의 용어는 그대로 들어가고, 매일 종료 처리가 문서를 닫을 때 꺼짐."""
    ended = document("STD-FIN-905", effective_from="2026-01-01", effective_to="2026-01-02")
    terms = [concept(f"KP-S{n}", f"출처검증표식{n}", source_doc_id=doc_id) for n, doc_id in enumerate((B, C, D, "STD-FIN-905"), 1)]
    pack = read(tmp_path / "pack", concepts=terms, docs=[*FORMS, ended])
    wide = read(tmp_path / "wide", pack_id="wide", docs=[document("STD-FIN-906", security_level="B", allowed_depts=["FIN"])],
                concepts=[concept("KP-W", "넓은표식", source_doc_id="STD-FIN-906")])

    async def check(bench):
        await bench.owner.execute("CREATE FUNCTION kp_term() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'synthetic'; END $$;"
                                  " CREATE TRIGGER kp_term BEFORE INSERT ON ontology_concept FOR EACH ROW EXECUTE FUNCTION kp_term()")
        with pytest.raises(asyncpg.RaiseError):
            await install(bench, pack)
        await bench.owner.execute("DROP TRIGGER kp_term ON ontology_concept; UPDATE document SET allowed_depts = '{FIN}', security_level = 'B' WHERE doc_id = 'STD-FIN-903'")
        await bench.owner.execute("UPDATE document SET current_version_id = NULL WHERE doc_id = $1", B)
        assert (await install(bench, pack))["status"] == "installed"
        look = "SELECT concept_id, source_doc_id, is_active, security_level FROM ontology_concept ORDER BY 1"
        rows = [("KP-S1", B, False, "C"), ("KP-S2", C, True, "B"), ("KP-S3", D, True, "C"), ("KP-S4", "STD-FIN-905", True, "C")]
        assert [tuple(r) for r in await bench.owner.fetch(look)] == rows
        dates = await bench.owner.fetchrow("SELECT effective_from, effective_to FROM document_version WHERE doc_id = 'STD-FIN-905'")
        assert tuple(dates) == (date(2026, 1, 1), date(2026, 1, 2))  # 머리말의 날짜 그대로. 설치한 날로 바뀌지 않음
        with pytest.raises(InstallError, match="^KP-W: open to more readers than its source document STD-FIN-906$"):
            await install(bench, wide)
        assert await state(bench, wide) is None
        assert await caller(bench.db, monkeypatch, capsys)("expire_due") == (0, 1, 0)
        assert [tuple(r) for r in await bench.owner.fetch(look)] == [*rows[:3], ("KP-S4", "STD-FIN-905", False, "C")]
    go(check)


def test_numbers_taken_by_uploads_before_and_during_the_install(tmp_path):
    """설치 전에 접수한 업로드의 번호와, 끊긴 사이 회사가 만든 문서의 번호. 이미 만든 연결도 꺼짐."""
    pack = read(tmp_path, docs=FORMS)

    async def check(bench):
        async with role_pool(bench.db, "rag_pipeline", max_size=3) as pool:
            await upload(pool, MemoryOriginalStore(), "# 처리를 기다리는 업로드", D)
            await bench.owner.execute(FAIL % A)
            with pytest.raises(asyncpg.RaiseError):  # 차례: D, C, B, A
                await install(bench, pack)
            assert len(await edges(bench)) == 3 and (await state(bench, pack))["other_documents"] == [D]
            taken = await PgIntake(pool).reserve("5b2f3c58-6c39-4c5f-8f5f-0d4b35c0f001", "", uploader="5b2f3c58-6c39-4c5f-8f5f-0d4b35c0f002", new_doc=True,
                                                 trace_id="kp", assign="STD-FIN-")
            assert taken == "STD-FIN-905"  # 설치하는 동안의 새 문서는 팩의 번호를 받지 않음
            await bench.owner.execute("DROP TRIGGER kp_fail ON document_version")
            await company_document(bench, A)
            done = await install(bench, pack)
            assert (done["other_documents"], done["skipped_documents"], done["revoked_links"]) == ([D, A], 2, {A: 1})
            assert await edges(bench) == [("precedes", B, C, B), ("precedes", B, C, C)]
    go(check)


def test_unknown_departments_stop_the_install_before_any_write(tmp_path):
    pack = read(tmp_path, docs=[*FORMS, document("STD-ZZZ-901", dept_owner="ZZZ")], concepts=[concept("KP-9", "묶음부서표식", dept_owner="YYY")])

    async def check(bench):
        with pytest.raises(InstallError, match=r"unknown or inactive departments .*: YYY, ZZZ$"):
            await install(bench, pack)
        assert await counts(bench) == (0, 0, 0) and await state(bench, pack) is None
    go(check)


def test_a_department_map_applies_to_documents_and_terms_and_stays_the_same(tmp_path):
    closed = document("STD-ZZZ-901", dept_owner="ZZZ", allowed_depts=["ZZZ", "FIN"], security_level="B")
    first = read(tmp_path / "one", docs=[closed, *FORMS], concepts=[concept("KP-B", "묶음부서표식", dept_owner="ZZZ", security_level="B", allowed_depts=["ZZZ"],
                                                                            source_doc_id="STD-ZZZ-901")])

    async def check(bench):
        await bench.owner.execute(FAIL % A)
        with pytest.raises(asyncpg.RaiseError):
            await install(bench, map_departments(first, {"ZZZ": "HR"}))
        await bench.owner.execute("DROP TRIGGER kp_fail ON document_version")
        for pack in (first, map_departments(first, {"ZZZ": "OPS"}), map_departments(first, {"ZZZ": "HR", "FIN": "OPS"})):
            with pytest.raises(InstallError, match='began with the department map {"FIN": "FIN", "ZZZ": "HR"}; finish it with the same map'):
                await install(bench, pack)
        assert (await install(bench, map_departments(first, {"ZZZ": "HR"})))["status"] == "installed"
        row = await bench.owner.fetchrow("SELECT dept_owner, allowed_depts, content_hash, version_id::text, raw_markdown FROM document JOIN document_version USING (doc_id)"
                                         " WHERE doc_id = 'STD-ZZZ-901'")
        same = document("STD-ZZZ-901", dept_owner="HR", allowed_depts=["HR", "FIN"], security_level="B")[0]  # 처음부터 그 코드로 적은 문서와 같은 판
        assert (row["dept_owner"], row["allowed_depts"], row["content_hash"], row["version_id"]) == ("HR", ["HR", "FIN"], same["content_hash"], same["version_id"])
        assert "ZZZ" not in row["raw_markdown"].split("---")[1].replace("STD-ZZZ-901", "")
        assert tuple(await bench.owner.fetchrow("SELECT dept_owner, allowed_depts FROM ontology_concept")) == ("HR", ["HR"])
    go(check)


def test_later_packs_send_a_department_elsewhere_only_after_the_earlier_one_closed(tmp_path):
    """팩마다 FIN 을 어디로 옮기는지. 견주는 것은 가장 최근 설치이고, 앞 표에 없던 부서(OPS)는 더해도 됨."""
    packs = [read(tmp_path / str(n), pack_id=f"p{n}", docs=[document(f"STD-FIN-91{n}"), *([document(f"STD-OPS-91{n}", dept_owner="OPS")] if n else [])])
             for n in range(4)]
    active = "UPDATE department SET is_active = $2 WHERE dept_code = $1"

    async def check(bench):
        async def refused(n, codes, message):
            with pytest.raises(InstallError, match=message):
                await install(bench, map_departments(packs[n], codes))
            assert await state(bench, packs[n]) is None

        await install(bench, packs[0])
        assert (await state(bench, packs[0]))["dept_map"] == {"FIN": "FIN"}
        await refused(1, {"FIN": "HR"}, r"\(FIN: FIN before, HR now\); set RAG_PACK_DEPT_MAP")  # FIN 이 아직 열려 있음
        await bench.owner.execute(active, "FIN", False)
        await refused(1, {}, "unknown or inactive departments .*: FIN$")
        assert (await install(bench, map_departments(packs[1], {"FIN": "HR"})))["status"] == "installed"
        assert (await state(bench, packs[1]))["dept_map"] == {"FIN": "HR", "OPS": "OPS"}
        await bench.owner.execute(active, "FIN", True)  # 다시 열려도 가장 최근의 HR 과 견줌
        await refused(2, {}, r"\(FIN: HR before, FIN now\)")
        await refused(2, {"FIN": "LGL", "OPS": "LGL"}, r"\(FIN: HR before, LGL now; OPS: OPS before, LGL now\)")
        assert (await install(bench, map_departments(packs[2], {"FIN": "HR"})))["status"] == "installed"
        await bench.owner.execute(active, "HR", False)
        assert (await install(bench, packs[3]))["status"] == "installed"
        owners = await bench.owner.fetch("SELECT doc_id, dept_owner FROM document WHERE doc_id LIKE 'STD-FIN-91%' ORDER BY 1")
        assert [r["dept_owner"] for r in owners] == ["FIN", "HR", "HR", "FIN"]
    go(check)


def test_the_result_tells_about_a_mistyped_map_and_a_map_that_came_too_late(tmp_path, monkeypatch):
    terms = read(tmp_path / "terms", concepts=[concept("KP-D", "묶음부서표식", dept_owner="FIN")])
    laws = read(tmp_path / "law", pack_id="law", kind="law", laws=[law("LAW-API-KP")])

    async def check(bench):
        monkeypatch.setenv("RAG_PACK_DATABASE_URL", bench.db.dsn("rag_pipeline"))
        monkeypatch.setenv("RAG_PACK_TARGET_DATABASE", bench.name)

        async def again(pack, codes):
            monkeypatch.setenv("RAG_PACK_DEPT_MAP", json.dumps(codes))
            return {k: v for k, v in (await apply_from_env(pack, TOKENIZER)).items() if k in ("status", "unused_departments", "installed_dept_map")}

        assert await again(terms, {"FNI": "OPS", "ENG": "HR"}) == {"status": "installed", "unused_departments": ["ENG", "FNI"]}
        assert await again(terms, {}) == {"status": "skipped"}
        assert await again(terms, {"FIN": "OPS"}) == {"status": "skipped", "installed_dept_map": {"FIN": "FIN"}}
        await install(bench, laws)
        assert await again(laws, {"FIN": "OPS"}) == {"status": "skipped", "unused_departments": ["FIN"]}
    go(check)


def test_an_install_that_put_nothing_in_is_not_bound_to_its_map(tmp_path):
    """첫 단위에서 실패한 설치의 표는 이 팩도 다른 팩도 묶지 않음. 회사가 이미 가진 문서를 건너뛰기만 한 설치도 같음."""
    first, other = read(tmp_path / "1", docs=FORMS), read(tmp_path / "2", pack_id="other", docs=[document("STD-FIN-920")])

    async def check(bench):
        await company_document(bench, D)
        for skipped in (0, 1):  # 첫 단위 D 는 회사 것이라 건너뜀, 둘째가 C
            await bench.owner.execute(f"CREATE FUNCTION kp_stop() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN IF NEW.metadata_json->>'completed' = '{skipped + 1}'"
                                      " THEN RAISE EXCEPTION 'synthetic'; END IF; RETURN NEW; END $$;"
                                      " CREATE TRIGGER kp_stop BEFORE UPDATE ON pipeline_checkpoint FOR EACH ROW EXECUTE FUNCTION kp_stop()")
            with pytest.raises(asyncpg.RaiseError):
                await install(bench, map_departments(first, {"FIN": "OPS"}))
            await bench.owner.execute("DROP TRIGGER kp_stop ON pipeline_checkpoint; DROP FUNCTION kp_stop()")
            saved = await state(bench, first)
            assert (saved["completed"], saved["changed_count"], saved["dept_map"]) == (skipped, 0, {"FIN": "OPS"})
        assert (await install(bench, map_departments(other, {"FIN": "HR"})))["status"] == "installed"
        assert (await install(bench, map_departments(first, {"FIN": "HR"})))["status"] == "installed"
        assert (await state(bench, first))["dept_map"] == {"FIN": "HR"}
        owners = await bench.owner.fetch("SELECT DISTINCT dept_owner FROM document WHERE doc_id <> $1", D)
        assert [r["dept_owner"] for r in owners] == ["HR"]
    go(check)


def test_an_interrupted_install_whose_department_closed_can_be_finished(tmp_path):
    """끊긴 사이 FIN 이 닫히고 다음 팩은 HR 로 옮긴 뒤에도, FIN 을 잠깐 다시 열면 처음 표로 끝낼 수 있음(DB 기록을 고치지 않음)."""
    first, other = read(tmp_path / "1", docs=FORMS), read(tmp_path / "2", pack_id="other", docs=[document("STD-FIN-920")])

    async def check(bench):
        await bench.owner.execute(FAIL % A)
        with pytest.raises(asyncpg.RaiseError):
            await install(bench, first)
        await bench.owner.execute("DROP TRIGGER kp_fail ON document_version; UPDATE department SET is_active = false WHERE dept_code = 'FIN'")
        assert (await install(bench, map_departments(other, {"FIN": "HR"})))["status"] == "installed"
        with pytest.raises(InstallError, match="reopen a department that was closed"):
            await install(bench, map_departments(first, {"FIN": "HR"}))
        await bench.owner.execute("UPDATE department SET is_active = true WHERE dept_code = 'FIN'")
        assert (await install(bench, first))["status"] == "installed"
    go(check)
