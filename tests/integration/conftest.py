"""통합 시험 준비(계획 4.2). `RAG_TEST_DATABASE_URL`·`RAG_INIT_SQL` 이 없으면 건너뜁니다.

세션마다 새 DB 를 만들어 init.sql 과 BM25 DDL(계약 2.6)을 돌리고 `tests/fixtures/retrieval_docs.json` 을 넣습니다.
DB 에 `enable_seqscan`·`enable_sort` 를 끄고 `hnsw.ef_search = 1` 을 걸어, 작은 데이터에서도 BM25·HNSW 인덱스
스캔으로 돌게 합니다(켜 두면 플래너가 문서부터 거른 뒤 정렬해 상위 K 채우기를 시험하지 못함).
"""
import asyncio
import dataclasses
import json
import math
import os
import unicodedata
import uuid
import zlib
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit

import asyncpg
import httpx
import pytest
from fakes import FakeLLM, tiny_tokenizer_path, tiny_tokenizer_sha256

from rag_api.settings import ontology
from rag_api.shared.config import Config
from rag_shared.embedding import EMBED_DIM, embed_text
from rag_shared.source_check import security_level
from rag_shared.tokenize import tsv_source

FIXTURE = json.loads((Path(__file__).parents[1] / "fixtures" / "retrieval_docs.json").read_text(encoding="utf-8"))
DOCS, CONCEPTS = FIXTURE["documents"], FIXTURE["concepts"]

# 시험 계정: 저장소 init.sql 은 시연 계정 시드를 뺐으므로(로그인 정보 노출 방지) 시험이 직접 넣음. 비밀번호 없음.
# 로그인 ID 는 옛 이메일 모양 그대로 둠(v2.2 부터 로그인은 login_id 필수 · email 선택). 메인기획 배포본 시드(다른 ID)와 따로 들어감
# (로그인 ID, 이름, 희망 부서, 부서, 겸직 부서, 역할, 상태)
USERS = [
    ("admin@company.com", "김관리", "COMMON", "COMMON", [], "admin", "active"),
    ("hr@company.com", "이인사", "HR", "HR", [], "dept_manager", "active"),
    ("fin@company.com", "박재무", "FIN", "FIN", [], "dept_manager", "active"),
    ("lgl@company.com", "최법무", "LGL", "LGL", [], "employee", "active"),
    ("ops.newhire@company.com", "정신입", "OPS", "OPS", [], "new_hire", "active"),
    ("cx@company.com", "강고객", "CX", "CX", [], "employee", "active"),
    ("pln@company.com", "조기획", "PLN", "PLN", ["SLS"], "employee", "active"),
    ("eng@company.com", "윤개발", "ENG", "ENG", [], "employee", "active"),
    ("inf@company.com", "신보안", "INF", "INF", [], "dept_manager", "active"),
    ("sls.newhire@company.com", "한영업", "SLS", "SLS", [], "new_hire", "active"),
    ("pending@company.com", "서대기", "HR", None, [], "new_hire", "pending"),
    ("inactive@company.com", "오퇴사", "FIN", "FIN", [], "employee", "inactive"),
    ("revision@company.com", "박보완", "ENG", None, [], "new_hire", "revision_requested"),
    ("rejected@company.com", "최거절", "SLS", None, [], "employee", "rejected"),
]

# 관련 법령(참고, 경계 계약 4.15) 합성 판: (법령 코드, 판, 상태, 시행일, 종료일, 조각들). 모두 "출장비 정산" 이 들어 있어
# 판 고르기가 없으면 다 나옴. 시행 중인 것은 LAW-T-001 v2(조각 둘)·005·006·007 → 법령마다 하나, 최대 3건
LAWS = [
    ("LAW-T-001", "v2", "active", "2026-01-01", None, ["출장비 정산 기준은 실비로 한다", "출장비 정산 기한은 귀임 후 14일로 한다"]),
    ("LAW-T-001", "v1", "active", "2020-01-01", "2025-12-31", ["출장비 정산 끝난 판 조문"]),  # 끝난 판
    ("LAW-T-003", "v1", "active", "2030-01-01", None, ["출장비 정산 시행 전 조문"]),         # 시행 전 판
    ("LAW-T-004", "v1", "repealed", "2020-01-01", None, ["출장비 정산 폐지된 조문"]),         # active 아님
    ("LAW-T-002", "v1", "scheduled", "2026-01-01", None, ["출장비 정산 예정 조문"]),          # active 아님(날짜는 시행 중)
    ("LAW-T-005", "v1", "active", "2026-01-01", "2030-12-31", ["출장비 정산 증빙 조문"]),
    ("LAW-T-006", "v1", "active", "2025-06-01", None, ["출장비 정산 회계 조문"]),
    ("LAW-T-007", "v1", "active", "2024-01-01", None, ["출장비 정산 세무 조문"]),
    # 판 경계(BOUNDARY_DAY 에 오늘 시행·오늘 종료는 시행 중, 내일 시행·어제 종료는 아님). 시험이 today=BOUNDARY_DAY 로 부름
    ("LAW-T-101", "v1", "active", "2031-03-10", None, ["경계표지 갑"]),
    ("LAW-T-102", "v1", "active", "2020-01-01", "2031-03-10", ["경계표지 을"]),
    ("LAW-T-103", "v1", "active", "2031-03-11", None, ["경계표지 병"]),
    ("LAW-T-104", "v1", "active", "2020-01-01", "2031-03-09", ["경계표지 정"]),
]
BOUNDARY_DAY = date(2031, 3, 10)
# 시험의 오늘(2026-11-25 · 실제 날짜, BOUNDARY_DAY 전)에 시행 중인 (법령 코드, 판). 경계 행 102·104 는 2031년까지라 여기에 듦
CURRENT_LAWS = {("LAW-T-001", "v2"), ("LAW-T-005", "v1"), ("LAW-T-006", "v1"), ("LAW-T-007", "v1"), ("LAW-T-102", "v1"), ("LAW-T-104", "v1")}


def fake_vec(text: str) -> list[float]:
    """글자로 정해지는 가짜 단위 벡터: 공백 뺀 글자 두 개씩을 1,024 칸에 셈."""
    s = "".join(unicodedata.normalize("NFC", text).lower().split())
    v = [0.0] * EMBED_DIM
    for a, b in zip(s, s[1:]):
        v[zlib.crc32((a + b).encode()) % EMBED_DIM] += 1.0
    n = math.hypot(*v) or 1.0
    return [x / n for x in v]


class FakeEmbedder:
    def __init__(self, fail: Exception | None = None):
        self.fail = fail

    def embed_query(self, text: str) -> list[float]:
        if self.fail:
            raise self.fail
        return fake_vec(text)

    def embed_passages(self, texts: list[str]) -> list[list[float]]:
        return [fake_vec(t) for t in texts]


def chunk_embed_text(doc: dict, section: str, content: str) -> str:
    return embed_text(doc["title"], None, None, section, content)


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
def test_dsn():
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
        await conn.executemany(
            "INSERT INTO user_account (login_id, name, requested_dept_code, dept_code, extra_depts, role, status, approved_at)"
            " VALUES ($1, $2, $3, $4::varchar, $5, $6, $7, CASE WHEN $4::varchar IS NULL THEN NULL ELSE NOW() END)"
            " ON CONFLICT (login_id) DO NOTHING", USERS)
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
def api(test_dsn, monkeypatch):
    """`api(async fn(client, conn), embedder=None, llm=None)` 를 앱 lifespan 안에서 httpx ASGI 전송으로 돌림(검색 API 계획 4.2).
    임베딩 클라이언트는 FakeEmbedder(또는 `embedder`), 답변 LLM 클라이언트는
    FakeLLM(또는 `llm(cfg)`)으로 바꿔 실제 임베딩·LLM 서버에 닿지 않음. 설정 환경 변수는 모두 지운 뒤 필요한 것만
    정함(셸 값에 흔들리지 않게)."""
    from rag_api import main  # 쓸 때만 불러옴: 앱이 필요 없는 DB 시험(검색 엔진)은 앱 모듈 없이도 돎
    for f in dataclasses.fields(Config):
        monkeypatch.delenv(f.name.upper(), raising=False)
    for k, v in {"DATABASE_URL": test_dsn, "ACTIVE_PACKS": "base,it_service",
                 "VECTOR_CHANNEL_ENABLED": "true", "EMBED_BASE_URL": "http://unused.invalid/v1",
                 "EMBED_TOKENIZER_PATH": tiny_tokenizer_path(), "EMBED_TOKENIZER_SHA256": tiny_tokenizer_sha256(),  # 서버는 토크나이저 없이는 시작하지 않음(계약 3.4)
                 "LLM_BASE_URL": "http://unused.invalid/v1", "LLM_MODEL": "unused"}.items():
        monkeypatch.setenv(k, v)

    def run(fn, embedder=None, llm=None):
        monkeypatch.setattr(main, "OpenAIEmbeddingClient", lambda *args: embedder or FakeEmbedder())
        monkeypatch.setattr(main, "LLMClient", llm or (lambda cfg: FakeLLM(cfg=cfg)))

        async def go():
            app = main.create_app()
            async with main.lifespan(app):
                transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
                async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                    conn = await asyncpg.connect(test_dsn)
                    try:
                        return await fn(client, conn)
                    finally:
                        await conn.close()
        return asyncio.run(go())
    return run
