"""통합 시험 준비(계획 4.2). `RAG_TEST_DATABASE_URL`·`RAG_INIT_SQL` 이 없으면 건너뜁니다.

세션마다 새 DB 를 만들어 init.sql 과 BM25 DDL(계약 2.6)을 돌리고 `tests/fixtures/retrieval_docs.json` 을 넣습니다.
DB 에 `enable_seqscan`·`enable_sort` 를 끄고 `hnsw.ef_search = 1` 을 걸어, 작은 데이터에서도 BM25·HNSW 인덱스
스캔으로 돌게 합니다(켜 두면 플래너가 문서부터 거른 뒤 정렬해 상위 K 채우기를 시험하지 못함).
"""
import asyncio
import dataclasses
import functools
import json
import os
import uuid
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit

import asyncpg
import httpx
import openapi_check
import pytest
import shared_db
from fakes import FakeLLM, tiny_tokenizer_path, tiny_tokenizer_sha256
from integration_accounts import ACCOUNTS
from integration_common import CONCEPTS, DOCS, LAWS, FakeEmbedder, apply_increment, chunk_embed_text, fake_vec

from rag_api.settings import ontology
from rag_api.shared.config import Config
from rag_shared.embedding import embed_text
from rag_shared.source_check import security_level
from rag_shared.tokenize import tsv_source


async def _load(conn) -> None:
    for d in DOCS:
        evidence = None
        await conn.execute(
            "INSERT INTO document (doc_id, title, doc_type, source_tier, knowledge_pack, dept_owner, allowed_depts,"
            " security_level, is_discoverable) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)",
            d["doc_id"], d["title"], d.get("doc_type", "official_policy"), d.get("source_tier", 1), d["pack"],
            d["dept_owner"], d["allowed_depts"], security_level(d), d.get("discoverable", False))
        for ver in d["versions"]:
            vid = await conn.fetchval(
                "INSERT INTO document_version (doc_id, doc_version, raw_markdown, content_hash, version_status)"
                " VALUES ($1, $2, '-', $3, $4) RETURNING version_id", d["doc_id"], ver["tag"], "0" * 64, ver["status"])
            for i, content in enumerate(ver["chunks"], 1):
                section = f"제{i}조"
                await conn.execute(
                    "INSERT INTO chunk (chunk_id, doc_id, version_id, chunk_index, section_path, content, tsv, embedding)"
                    " VALUES ($1, $2, $3, $4, $5, $6, to_tsvector('simple', $7), $8::halfvec)",
                    f"{d['doc_id']}::{ver['tag']}::c{i:03d}", d["doc_id"], vid, i, section, content,
                    tsv_source(d["title"], section, content),
                    str(fake_vec(chunk_embed_text(d, section, content))))
            if ver.get("current"):
                await conn.execute("UPDATE document SET current_version_id = $1 WHERE doc_id = $2", vid, d["doc_id"])
                evidence = vid
        evidence = evidence or vid
        for rel, sub, obj, *cond in d.get("edges", []):  # 그 문서가 출처인 승인 명제. 근거 판은 현행 판(없으면 마지막 판)
            await conn.execute(
                "INSERT INTO knowledge_assertion (relation_type, subject_key, subject_name, object_key, object_name,"
                " condition_json, source_doc_id, evidence_version_id, security_level, allowed_depts, status)"
                " VALUES ($1, $2, $2, $3, $3, $4::jsonb, $5, $6, $7, $8, 'approved')",
                rel, sub, obj, json.dumps(cond[0] if cond else {}, ensure_ascii=False), d["doc_id"], evidence,
                security_level(d), d["allowed_depts"])


async def _load_laws(conn) -> None:
    for code, ver, status, start, end, chunks in LAWS:
        title = f"[법령 원문] {code} 시험법"
        lvid = await conn.fetchval(
            "INSERT INTO law_reference (doc_code, law_version, title, effective_from, effective_to, content_markdown, status)"
            " VALUES ($1, $2, $3, $4, $5, '-', $6) RETURNING law_version_id",
            code, ver, title, date.fromisoformat(start), end and date.fromisoformat(end), status)
        for i, content in enumerate(chunks, 1):
            section = f"제{i}조"
            await conn.execute(
                "INSERT INTO law_chunk (law_chunk_id, law_version_id, doc_code, chunk_index, section_path, content, tsv, embedding)"
                " VALUES ($1, $2, $3, $4, $5, $6, to_tsvector('simple', $7), $8::halfvec)",
                f"{code}::{ver}::c{i:03d}", lvid, code, i, section, content, tsv_source(title, section, content),
                str(fake_vec(embed_text(title, None, None, section, content))))


@pytest.fixture(scope="session")
def shared_dsn():
    url, init_sql = os.environ.get("RAG_TEST_DATABASE_URL"), os.environ.get("RAG_INIT_SQL")
    if not url or not init_sql:
        pytest.skip("RAG_TEST_DATABASE_URL·RAG_INIT_SQL 이 없음")
    name = f"rag_test_{uuid.uuid4().hex[:8]}"
    dsn = urlsplit(url)._replace(path="/" + name).geturl()

    async def setup():
        admin = await asyncpg.connect(url)
        await admin.execute(f'CREATE DATABASE "{name}"')
        await admin.execute(f'ALTER DATABASE "{name}" SET enable_seqscan = off')
        await admin.execute(f'ALTER DATABASE "{name}" SET enable_sort = off')
        await admin.execute(f'ALTER DATABASE "{name}" SET hnsw.ef_search = 1')
        # 설치의 DB 기본 시간대 설정이 빠진 경우(서버 시간대가 UTC 등): 앱이 연결마다 Asia/Seoul 을 정해 한국 시각으로 쓰는지 봄(auth 계획 4.2)
        await admin.execute(f'ALTER DATABASE "{name}" SET timezone = \'UTC\'')
        await admin.close()
        conn = await asyncpg.connect(dsn)
        await conn.execute(Path(init_sql).read_text(encoding="utf-8"))
        await apply_increment(conn, "20261208_01_ingest_reservation_recovery")
        await apply_increment(conn, "20261209_03_settings")
        await conn.execute("ALTER TABLE public.system_setting OWNER TO rag_db_migrator")  # 서버처럼 이관 역할이 주인
        await apply_increment(conn, "20261210_01_document_workflow_review")
        await apply_increment(conn, "20261220_01_ingest_accepted_scope")
        await apply_increment(conn, "20261223_05_stored_value_checks")  # 팩 설치 · 사전 읽기 · 접수가 저장 값 제약 아래에서 도는지
        await apply_increment(conn, "20261223_02_system_setting_checks")
        await apply_increment(conn, "20261226_01_upload_formats")  # 접수 · 워커 · 문서 관리가 읽고 쓰는 형식 칸
        await apply_increment(conn, "20261226_03_narrow_document_access")  # 되돌리기 · 되살리기가 열람 값을 좁히는 함수
        await apply_increment(conn, "20261226_04_answer_record")  # 답변마다 두 줄을 씀
        await apply_increment(conn, "20261231_07_answer_llm_version")  # 그 줄에 LLM 의 이름
        await apply_increment(conn, "20261231_11_index_profile")  # 원격 임베딩에 보낸 것
        await apply_increment(conn, "20261227_03_admin_without_extra_depts")
        await apply_increment(conn, "20261228_03_model_artifact")  # 답변이 쓰는 모델을 두는 표
        await apply_increment(conn, "20261228_04_answer_label")  # 신고 상세가 읽는 표시 칸
        await apply_increment(conn, "20261228_05_model_gate")
        await apply_increment(conn, "20261228_06_training_data")  # 표시된 답변만 주는 함수
        await apply_increment(conn, "20261227_11_original_gone")
        await apply_increment(conn, "20261229_01_offboarding_purge")  # 계정 찾기가 읽는 폐기의 기록
        await apply_increment(conn, "20261231_02_account_end_date")  # 두 앱이 시작할 때와 요청마다 보는 칸
        await apply_increment(conn, "20261231_04_account_access")  # 서버가 시작할 때와 요청마다 보는 표
        await apply_increment(conn, "20261231_06_document_entry")  # 워커가 판에 남기는 급여의 경고
        await apply_increment(conn, "20261231_10_company_words")  # 질문을 가릴지를 저장하는 시험
        await apply_increment(conn, "20261231_12_pii_review")  # 워커가 걸린 자리를 적고 검수 화면이 읽는 표
        await apply_increment(conn, "20261231_13_pii_and_copy_ban")
        await conn.executemany(
            "INSERT INTO user_account (login_id, name, requested_dept_code, dept_code, extra_depts, role, status, approved_at)"
            " VALUES ($1, $2, $3, $4::varchar, $5, $6, $7, CASE WHEN $4::varchar IS NULL THEN NULL ELSE NOW() END)"
            " ON CONFLICT (login_id) DO NOTHING", ACCOUNTS.values())
        for c in CONCEPTS:
            await conn.execute(
                "INSERT INTO ontology_concept (concept_id, canonical_term, synonyms, related_doc_ids, description, knowledge_pack, dept_owner,"
                " security_level, allowed_depts) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)", c["concept_id"], c["canonical_term"],
                c["synonyms"], c["related_doc_ids"], c["description"], c["knowledge_pack"], c.get("dept_owner"),
                c.get("security_level", "C"), c.get("allowed_depts", ["ALL_EMP"]))
        ontology._current = None
        await ontology.reload_if_changed(conn)  # init.sql 시드 + 시험 개념으로 사전을 올림
        await _load(conn)
        await _load_laws(conn)
        await conn.close()

    async def teardown():
        admin = await asyncpg.connect(url)
        await admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        await admin.close()

    asyncio.run(setup())
    yield dsn
    asyncio.run(teardown())


@pytest.fixture(scope="session")
def test_dsn(shared_dsn):
    return shared_dsn


@pytest.fixture(scope="module", autouse=True)
def _shared_db_as_found(request):
    """함께 쓰는 DB 의 권한과 설정은 시험이 실패해도 파일마다 처음대로."""
    uses = any("test_dsn" in getattr(item, "fixturenames", ()) for item in request.session.items if item.path == request.path)
    if not uses or not os.environ.get("RAG_TEST_DATABASE_URL") or not os.environ.get("RAG_INIT_SQL"):
        yield
        return
    dsn = request.getfixturevalue("shared_dsn")
    before = asyncio.run(shared_db.look(dsn))
    yield
    asyncio.run(shared_db.put_back(dsn, before))


@pytest.fixture
def with_pool(test_dsn):
    """`with_pool(async fn(pool))` 를 새 이벤트 루프에서 돌림."""
    def run(fn):
        async def main():
            pool = await asyncpg.create_pool(test_dsn)
            try:
                return await fn(pool)
            finally:
                await pool.close()
        return asyncio.run(main())
    return run


@pytest.fixture
def engines_up(monkeypatch):
    """가짜 임베딩 · LLM 은 늘 살아 있음: 없는 주소에 물으면 죽었다고 보아 대체 답이 나옴. 상태를 묻는 것은 test_server_state.py."""
    from rag_shared.engine_health import Engines
    from rag_shared.server_state import Probe

    async def answers():
        pass
    monkeypatch.setattr(Engines, "_probe", lambda self, url: Probe(answers))


@pytest.fixture
def api(test_dsn, monkeypatch, engines_up):
    """`api(async fn(client, conn), embedder=None, llm=None)` 를 앱 lifespan 안에서 httpx ASGI 전송으로 돌림(검색 API 계획 4.2).
    임베딩 클라이언트는 FakeEmbedder(또는 `embedder`), 답변 LLM 클라이언트는
    FakeLLM(또는 `llm(cfg, approve=...)`)으로 바꿔 실제 임베딩·LLM 서버에 닿지 않음. 설정 환경 변수는 모두 지운 뒤 필요한 것만
    정함(셸 값에 흔들리지 않게)."""
    from rag_api.knowledge_engine.pg_backend import build_search
    from rag_api import main  # 쓸 때만 불러옴: 앱이 필요 없는 DB 시험(검색 엔진)은 앱 모듈 없이도 돎
    for f in dataclasses.fields(Config):
        monkeypatch.delenv(f.name.upper(), raising=False)
    for k, v in {"DATABASE_URL": test_dsn,
                 "VECTOR_CHANNEL_ENABLED": "true", "EMBED_BASE_URL": "http://127.0.0.1:1/v1",
                 "EMBED_TOKENIZER_PATH": tiny_tokenizer_path(), "EMBED_TOKENIZER_SHA256": tiny_tokenizer_sha256(),  # 서버는 토크나이저 없이는 시작하지 않음(계약 3.4)
                 "LLM_BASE_URL": "http://unused.invalid/v1", "LLM_MODEL": "unused"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(main, "build_search", functools.partial(build_search, waits=False))  # 찾기의 최소 시간은 test_engine.py
    monkeypatch.setattr(main, "_embeds_as_promised", lambda *args: True)  # 가짜 임베딩이라 모델은 확인하지 않음(test_embed_check.py)

    def run(fn, embedder=None, llm=None):
        monkeypatch.setattr(main, "OpenAIEmbeddingClient", lambda *args: embedder or FakeEmbedder())
        monkeypatch.setattr(main, "LLMClient", llm or (lambda cfg, *, approve=None: FakeLLM(cfg=cfg)))

        async def go():
            app = main.create_app()
            async with main.lifespan(app):
                transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)

                async def conforms(res):  # 모든 응답이 그 경로의 OpenAPI 응답 문서와 맞는지(Swagger = 실제)
                    await res.aread()
                    openapi_check.check(app, res)
                async with httpx.AsyncClient(transport=transport, base_url="http://test", event_hooks={"response": [conforms]}) as client:
                    conn = await asyncpg.connect(test_dsn)
                    try:
                        return await fn(client, conn)
                    finally:
                        await conn.close()
        return asyncio.run(go())
    return run
