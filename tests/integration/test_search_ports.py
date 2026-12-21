"""검색 포트 6종 · 원본 저장소 재확인 계약 시험 13종(검색 포트·어댑터 구현 계획 5절).

어댑터 조립 함수(`adapter_factory`)를 매개변수로 받아 돌립니다. 새 검색 엔진 어댑터를 붙일 때
이 파일의 `adapter_factory` 에 조립 함수를 더해 같은 13개 불변식을 검증합니다.
DB 환경 변수(`RAG_TEST_DATABASE_URL` · `RAG_INIT_SQL`)가 없으면 다른 통합 시험처럼 건너뜁니다.
"""
import asyncio
import math
import os
import uuid
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

import asyncpg
import pytest
from integration_common import FakeEmbedder, fake_vec

from rag_api.auth.context import AuthContext
from rag_api.contracts.search import ArchiveSearchRequest
from rag_api.knowledge_engine.acl import access_filter, active_packs
from rag_api.knowledge_engine.engine import KnowledgeEngine
from rag_api.knowledge_engine.pg_backend import build_pg_search
from rag_api.knowledge_engine.ports import GraphEdge, IndexUnavailable, KeywordHit, VectorHit
from rag_api.knowledge_engine.types import RetrievalQuery, Status
from rag_api.settings import ontology
from rag_api.shared.config import Config
from rag_shared.tokenize import tokenize_ko, tsv_source
from rag_shared.version_header import split_header

NOW = datetime(2026, 12, 9, 9, 0)
TODAY = date(2026, 12, 9)
YESTERDAY = TODAY - timedelta(days=1)
TOMORROW = TODAY + timedelta(days=1)


def _user(status: str, dept: str, role: str = "EMPLOYEE", extra=()) -> AuthContext:
    return AuthContext(principal_type="user", user_id=uuid.uuid4(), status=status, dept_code=dept,
                       extra_depts=list(extra), role=role, active_pack="it_service", snapshot_at=NOW)


ACTORS = {
    "anon": AuthContext(principal_type="anonymous", active_pack="it_service", snapshot_at=NOW),
    "pending": _user("PENDING", "HR"),
    "revision": _user("REVISION_REQ", "FIN"),
    "rejected": _user("REJECTED", "HR"),
    "system": AuthContext(principal_type="system", active_pack="it_service", snapshot_at=NOW),
    "hr": _user("ACTIVE", "HR"),
    "fin": _user("ACTIVE", "FIN"),
    "admin_ops": _user("ACTIVE", "OPS", role="ADMIN"),
    "admin_hr": _user("ACTIVE", "HR", role="ADMIN"),
}


def _cfg(**kw) -> Config:
    return Config(database_url="unused", **kw)


def _front(body: str, depts: str = "ALL_EMP", level: str = "C", extra: str = "") -> str:
    return f"---\nallowed_depts: [{depts}]\nsecurity_level: {level}\n{extra}---\n{body}"


async def _insert_chunk(conn, doc_id: str, tag: str, version_id, idx: int, title: str, section: str, content: str,
                        *, vec_text: str | None = None, table: str = "chunk") -> str:
    cid = f"{doc_id}::{tag}::c{idx:03d}"
    await conn.execute(
        f"INSERT INTO {table} (chunk_id, doc_id, version_id, chunk_index, section_path, content, tsv, embedding)"
        " VALUES ($1, $2, $3, $4, $5, $6, to_tsvector('simple', $7), $8::halfvec)",
        cid, doc_id, version_id, idx, section, content,
        tsv_source(title, section, content),
        str(fake_vec(vec_text if vec_text is not None else f"{title}\n{section}\n{content}")),
    )
    return cid


async def _add_doc(conn, doc_id: str, *, title: str, doc_type: str = "official_policy", pack: str = "base",
                   dept_owner: str = "COMMON", allowed_depts: list[str], level: str,
                   versions: list[dict]) -> dict[str, uuid.UUID]:
    await conn.execute(
        "INSERT INTO document (doc_id, title, doc_type, source_tier, knowledge_pack, dept_owner, allowed_depts, security_level)"
        " VALUES ($1, $2, $3, 1, $4, $5, $6::varchar[], $7)",
        doc_id, title, doc_type, pack, dept_owner, allowed_depts, level,
    )
    vids: dict[str, uuid.UUID] = {}
    for v in versions:
        raw = v.get("raw", "-")
        vid = await conn.fetchval(
            "INSERT INTO document_version (doc_id, doc_version, raw_markdown, content_hash, version_status, effective_from, effective_to)"
            " VALUES ($1, $2, $3, $4, $5, $6, $7) RETURNING version_id",
            doc_id, v["tag"], raw, v.get("hash", uuid.uuid4().hex + uuid.uuid4().hex),
            v.get("status", "active"), v.get("effective_from", date(2025, 1, 1)), v.get("effective_to"),
        )
        vids[v["tag"]] = vid
        if v.get("current"):
            await conn.execute("UPDATE document SET current_version_id = $1 WHERE doc_id = $2", vid, doc_id)
        table = v.get("chunk_table", "chunk")
        meta, _ = split_header(raw)
        chunk_title = meta["title"] if isinstance(meta.get("title"), str) and meta["title"] else title
        for idx, ch in enumerate(v.get("chunks", ()), 1):
            if isinstance(ch, tuple):
                section, content, vec_text = ch
            else:
                section, content, vec_text = f"제{idx}조", ch, None
            await _insert_chunk(conn, doc_id, v["tag"], vid, idx, chunk_title, section, content,
                                vec_text=vec_text, table=table)
    return vids


async def _seed_contract_corpus(conn) -> dict:
    """13개 계약 시험이 공유하는 고정 말뭉치. `term_stats` 검증을 위해 현행 청크 토큰 통계도 함께 계산해 돌려줍니다."""
    versions: dict[str, dict[str, uuid.UUID]] = {}
    current_texts: list[str] = []

    async def add(doc_id, *, title, chunks, level, allowed_depts, pack="base", dept_owner="COMMON",
                  doc_type="official_policy", effective_to=None, is_current=True, status="active",
                  extra_versions=()):
        cur_ver = {"tag": "v1.0", "status": status, "current": is_current, "effective_to": effective_to, "chunks": chunks}
        vids = await _add_doc(conn, doc_id, title=title, doc_type=doc_type, pack=pack, dept_owner=dept_owner,
                              allowed_depts=allowed_depts, level=level, versions=[cur_ver, *extra_versions])
        versions[doc_id] = vids
        if is_current and status == "active" and (effective_to is None or effective_to >= TODAY):
            for idx, ch in enumerate(chunks, 1):
                section, content = (ch[0], ch[1]) if isinstance(ch, tuple) else (f"제{idx}조", ch)
                current_texts.append(tsv_source(title, section, content))

    # 1~3. 열람 · 현행 · 팩 · 참고 사례
    await add("SP-PUB", title="공개 기준", level="D", allowed_depts=["PUBLIC"],
              chunks=["계약검증 공개 공통 기준", "공개 두번째 조항 특화단어"])
    await add("SP-ALL", title="전사 서식", level="C", allowed_depts=["ALL_EMP"], dept_owner="OPS",
              doc_type="standard_template", effective_to=TODAY, chunks=["계약검증 전사 표준 서식"])
    await add("SP-HR-B", title="인사 규정", level="B", allowed_depts=["HR"], pack="it_service", dept_owner="HR",
              chunks=["계약검증 인사 부서 규정"])
    await add("SP-FIN-B", title="재무 규정", level="B", allowed_depts=["FIN"], pack="it_service", dept_owner="FIN",
              chunks=["계약검증 재무 부서 규정"])
    await add("SP-HR-A", title="인사 기밀", level="A", allowed_depts=["HR"], dept_owner="HR",
              chunks=["계약검증 인사 기밀 가급"])
    await add("SP-ECO", title="이커머스 규정", level="D", allowed_depts=["PUBLIC"], pack="ecommerce",
              chunks=["계약검증 이커머스 팩 전용"])
    await add("SP-BENCH-PACK", title="외부 참고", level="D", allowed_depts=["PUBLIC"], pack="benchmark",
              doc_type="benchmark_reference", chunks=["계약검증 벤치마크 팩 참고"])
    await add("SP-ITS-BENCH", title="업종 참고사례", level="D", allowed_depts=["PUBLIC"], pack="it_service",
              doc_type="benchmark_reference", chunks=["계약검증 업종팩 참고사례"])
    await add("SP-EXPIRED", title="종료 문서", level="D", allowed_depts=["PUBLIC"], effective_to=YESTERDAY,
              chunks=["계약검증 어제 종료 판"])
    await add("SP-NOPTR", title="포인터 없음", level="D", allowed_depts=["PUBLIC"], is_current=False,
              chunks=["계약검증 포인터 누락 판"])
    await add("SP-PENDING-VER", title="검수대기 문서", level="D", allowed_depts=["PUBLIC"], status="pending_review",
              chunks=["계약검증 검수대기 판"])
    await add("SP-REJECTED-VER", title="반려 문서", level="D", allowed_depts=["PUBLIC"], status="rejected",
              chunks=["계약검증 반려 판"])
    await add("SP-HISTORY", title="개정 이력 문서", level="D", allowed_depts=["PUBLIC"],
              chunks=["계약검증 현행판 본문"],
              extra_versions=[{
                  "tag": "v0.9", "status": "archived", "current": False, "chunk_table": "chunk_history",
                  "effective_from": date(2024, 1, 1), "effective_to": date(2024, 12, 31),
                  "chunks": ["계약검증 지난판 이력청크"],
              }])

    # 4. 거른 뒤 상위 K: 권한 밖(HR) 청크 4개가 공개 청크 3개보다 점수가 높음
    await add("SP-TOPK-PRIV", title="상위케이 인사", level="B", allowed_depts=["HR"], dept_owner="HR",
              chunks=[("제1조", "상위케이 상위케이 상위케이 기준 하나", "상위케이"),
                      ("제2조", "상위케이 상위케이 상위케이 기준 둘", "상위케이"),
                      ("제3조", "상위케이 상위케이 상위케이 기준 셋", "상위케이"),
                      ("제4조", "상위케이 상위케이 상위케이 기준 넷", "상위케이")])
    for i in (1, 2, 3):
        await add(f"SP-TOPK-PUB-{i}", title=f"공개 안내 {i}", level="D", allowed_depts=["PUBLIC"],
                  chunks=[("제1조", f"상위케이 공개 안내 항목 {i}", f"상위케이 일반 설명 문장 {i}")])

    # 5. 동점 순서: B 를 먼저 적재해도 chunk_id 순(A → B)
    for doc_id in ("SP-TIE-B", "SP-TIE-A"):
        await add(doc_id, title="동점테스트", level="D", allowed_depts=["PUBLIC"],
                  chunks=[("제1조", "동점토큰 동일문장", "동점토큰 동일문장")])

    # 10. 대표 청크: Z 를 먼저 적재, Z 는 2번 청크가 일치, A 는 불일치(1번 청크 + bm25=None)
    await add("SP-REP-Z", title="별도문서 Z", level="D", allowed_depts=["PUBLIC"],
              chunks=["일반 첫번째 문단", "특화어휘 일치 문단"])
    await add("SP-REP-A", title="별도문서 A", level="D", allowed_depts=["PUBLIC"],
              chunks=["무관 첫번째 문단", "무관 두번째 문단"])

    # 7. 법령: 시행 당일·종료 당일 포함, 미래·과거·scheduled·repealed 제외, 동점 chunk_id 순
    law_rows = [
        ("LAW-SP-START", "v1", "active", TODAY, None, "시행경계표지 시행당일 조문", None),
        ("LAW-SP-END", "v1", "active", date(2025, 1, 1), TODAY, "시행경계표지 종료당일 조문", None),
        ("LAW-SP-FUTURE", "v1", "active", TOMORROW, None, "시행경계표지 내일시행 조문", None),
        ("LAW-SP-PAST", "v1", "active", date(2025, 1, 1), YESTERDAY, "시행경계표지 어제종료 조문", None),
        ("LAW-SP-SCHED", "v1", "scheduled", date(2025, 1, 1), None, "시행경계표지 예정상태 조문", None),
        ("LAW-SP-REPEAL", "v1", "repealed", date(2025, 1, 1), None, "시행경계표지 폐지상태 조문", None),
        ("LAW-SP-TIE-B", "v1", "active", date(2025, 1, 1), None, "동점조항 동일내용", "동점조항 동일내용"),
        ("LAW-SP-TIE-A", "v1", "active", date(2025, 1, 1), None, "동점조항 동일내용", "동점조항 동일내용"),
    ]
    for code, ver, st, ef, et, content, vec_key in law_rows:
        title = "동점조항" if vec_key else f"[법령 원문] {code}"
        lvid = await conn.fetchval(
            "INSERT INTO law_reference (doc_code, law_version, title, effective_from, effective_to, content_markdown, status)"
            " VALUES ($1, $2, $3, $4, $5, '-', $6) RETURNING law_version_id",
            code, ver, title, ef, et, st,
        )
        await conn.execute(
            "INSERT INTO law_chunk (law_chunk_id, law_version_id, doc_code, chunk_index, section_path, content, tsv, embedding)"
            " VALUES ($1, $2, $3, 1, '제1조', $4, to_tsvector('simple', $5), $6::halfvec)",
            f"{code}::{ver}::c001", lvid, code, content,
            tsv_source(title, "제1조", content),
            str(fake_vec(vec_key or f"{title}\n제1조\n{content}")),
        )

    # 8. 그래프 명제
    assertions = [
        ("precedes", "SP-PUB", "SP-ALL", "SP-PUB", versions["SP-PUB"]["v1.0"], "approved", True),
        ("requiresForm", "SP-PUB", "SP-ALL", "SP-PUB", None, "approved", True),
        ("precedes", "SP-ALL", "SP-HR-B", "SP-HR-B", versions["SP-HR-B"]["v1.0"], "approved", True),
        ("precedes", "SP-PUB", "SP-HISTORY", "SP-HISTORY", versions["SP-HISTORY"]["v0.9"], "approved", True),  # 지난 근거 판
        ("precedes", "SP-PUB", "SP-FIN-B", "SP-PUB", versions["SP-PUB"]["v1.0"], "candidate", True),  # 미승인(후보)
        ("precedes", "SP-PUB", "SP-HR-A", "SP-PUB", versions["SP-PUB"]["v1.0"], "revoked", True),  # 철회됨
        ("precedes", "SP-PUB", "SP-ECO", "SP-PUB", versions["SP-PUB"]["v1.0"], "approved", False),  # 비활성
        ("precedes", "SP-EXPIRED", "SP-PUB", "SP-EXPIRED", versions["SP-EXPIRED"]["v1.0"], "approved", True),  # 종료 출처
    ]
    for rel, sub, obj, src, ev_id, st, active in assertions:
        await conn.execute(
            "INSERT INTO knowledge_assertion (relation_type, subject_key, subject_name, object_key, object_name,"
            " condition_json, source_doc_id, evidence_version_id, security_level, allowed_depts, status, is_active)"
            " VALUES ($1, $2, $2, $3, $3, '{}'::jsonb, $4, $5, 'D', '{PUBLIC}', $6, $7)",
            rel, sub, obj, src, ev_id, st, active,
        )

    # 12. 이전 자료 검색(ArchiveSearch)
    async def add_arc(doc_id, *, title=None, level="C", allowed_depts=("ALL_EMP",), dept_owner="HR",
                      cur_raw, cur_chunks, cur_from=date(2025, 1, 1), cur_to=None,
                      old_raw=None, old_status="archived", old_chunks=(), old_from=date(2024, 1, 1), old_to=date(2024, 12, 31)):
        t = title or doc_id
        vers = [{"tag": "v2.0", "status": "active", "current": True, "raw": cur_raw,
                 "effective_from": cur_from, "effective_to": cur_to, "chunks": cur_chunks}]
        if old_raw is not None:
            vers.append({"tag": "v1.0", "status": old_status, "current": False, "raw": old_raw,
                         "effective_from": old_from, "effective_to": old_to, "chunk_table": "chunk_history",
                         "chunks": old_chunks})
        vids = await _add_doc(conn, doc_id, title=t, dept_owner=dept_owner,
                              allowed_depts=list(allowed_depts), level=level, versions=vers)
        versions[doc_id] = vids
        if cur_to is None or cur_to >= TODAY:
            meta, _ = split_header(cur_raw)
            ct = meta["title"] if isinstance(meta.get("title"), str) and meta["title"] else t
            for idx, ch in enumerate(cur_chunks, 1):
                current_texts.append(tsv_source(ct, f"제{idx}조", ch))

    await add_arc("SP-ARC-OK", cur_raw="현행 별도 문장", cur_chunks=["현행 별도 문장"],
                  old_raw=_front("아카이브계약 이전판 청크 본문"), old_chunks=["아카이브계약 이전판 청크 본문"])
    await add_arc("SP-ARC-CHUNKLESS", cur_raw="현행 무관 문장", cur_chunks=["현행 무관 문장"],
                  old_raw=_front("아카이브계약 원문폴백 본문"), old_chunks=[])  # 청크 없음 → 원문 경로
    await add_arc("SP-ARC-DUAL-ACL", cur_raw="현행 무관 문장", cur_chunks=["현행 무관 문장"],
                  old_raw=_front("아카이브계약 인사전용 이전판", depts="HR", level="B"),
                  old_chunks=["아카이브계약 인사전용 이전판"])
    await add_arc("SP-ARC-CURR-A", level="A", allowed_depts=("HR",),
                  cur_raw=_front("아카이브계약 현행가급 본문", depts="HR", level="A"),
                  cur_chunks=["아카이브계약 현행가급 본문"])
    await add_arc("SP-ARC-PAST-A", level="B", allowed_depts=("HR",),
                  cur_raw="현행 무관 문장", cur_chunks=["현행 무관 문장"],
                  old_raw=_front("아카이브계약 과거가급 본문", depts="HR", level="A"),
                  old_chunks=["아카이브계약 과거가급 본문"])
    await add_arc("SP-ARC-REJ", cur_raw="현행 무관 문장", cur_chunks=["현행 무관 문장"],
                  old_raw=_front("아카이브계약 반려판 본문"), old_status="rejected",
                  old_chunks=["아카이브계약 반려판 본문"])
    await add_arc("SP-ARC-TITLE-ONLY", title="아카이브계약 제목전용",
                  cur_raw="완전히 다른 본문 문장", cur_chunks=["완전히 다른 본문 문장"])
    await add_arc("SP-ARC-EXPIRE-DAY", cur_raw="아카이브계약 종료일경계 본문",
                  cur_chunks=["아카이브계약 종료일경계 본문"], cur_to=TODAY)

    expected_df = Counter(tok for txt in current_texts for tok in set(txt.split()))
    return {"versions": versions, "expected_n": len(current_texts), "expected_df": dict(expected_df)}


@pytest.fixture(scope="module", params=[pytest.param(build_pg_search, id="pg")])
def adapter_factory(request):
    return request.param


@pytest.fixture(scope="module")
def ports_env():
    url, init_sql = os.environ.get("RAG_TEST_DATABASE_URL"), os.environ.get("RAG_INIT_SQL")
    if not url or not init_sql:
        pytest.skip("RAG_TEST_DATABASE_URL·RAG_INIT_SQL 이 없음")
    name = f"rag_ports_test_{uuid.uuid4().hex[:8]}"
    dsn = urlsplit(url)._replace(path="/" + name).geturl()

    async def setup():
        admin = await asyncpg.connect(url)
        await admin.execute(f'CREATE DATABASE "{name}"')
        await admin.execute(f'ALTER DATABASE "{name}" SET enable_seqscan = off')
        await admin.execute(f'ALTER DATABASE "{name}" SET enable_sort = off')
        await admin.execute(f'ALTER DATABASE "{name}" SET hnsw.ef_search = 1')
        await admin.execute(f'ALTER DATABASE "{name}" SET timezone = \'UTC\'')
        await admin.close()
        conn = await asyncpg.connect(dsn)
        try:
            await conn.execute(Path(init_sql).read_text(encoding="utf-8"))
            ontology._current = None
            await ontology.reload_if_changed(conn)
            return await _seed_contract_corpus(conn)
        finally:
            await conn.close()

    async def teardown():
        admin = await asyncpg.connect(url)
        await admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        await admin.close()

    try:
        meta = asyncio.run(setup())
        yield {"dsn": dsn, **meta}
    finally:
        asyncio.run(teardown())


@pytest.fixture
def run_ports(ports_env, adapter_factory):
    def _run(fn, *, embedder=None, config=None):
        async def go():
            pool = await asyncpg.create_pool(ports_env["dsn"])
            try:
                bundle = adapter_factory(pool, embedder or FakeEmbedder(), config or _cfg())
                return await fn(bundle, pool)
            finally:
                await pool.close()
        return asyncio.run(go())
    return _run


def _flt(who: str, *, include_benchmark: bool = False, today: date = TODAY,
         dept_filter=(), doc_types=(), doc_ids=()):
    ctx = ACTORS[who]
    return access_filter(ctx, active_packs(ctx, include_benchmark), today,
                         dept_filter=dept_filter, doc_types=doc_types, doc_ids=doc_ids)


# 1. 열람: 부서 B급·소속 밖 A급·비로그인·승인 전(PENDING·REVISION_REQ·REJECTED)·시스템·ADMIN
def test_contract_01_acl_isolation(run_ports):
    expected_base = {
        "anon": {"SP-PUB", "SP-HISTORY"},
        "pending": {"SP-PUB", "SP-HISTORY"},
        "revision": {"SP-PUB", "SP-HISTORY"},
        "rejected": {"SP-PUB", "SP-HISTORY"},
        "system": {"SP-PUB", "SP-HISTORY", "SP-ALL"},
        "hr": {"SP-PUB", "SP-HISTORY", "SP-ALL", "SP-HR-B", "SP-HR-A"},
        "fin": {"SP-PUB", "SP-HISTORY", "SP-ALL", "SP-FIN-B"},
        "admin_ops": {"SP-PUB", "SP-HISTORY", "SP-ALL", "SP-HR-B", "SP-FIN-B"},  # 소속 밖 A급(SP-HR-A) 제외
        "admin_hr": {"SP-PUB", "SP-HISTORY", "SP-ALL", "SP-HR-B", "SP-FIN-B", "SP-HR-A"},  # 소속 A급 포함
    }
    scope = {"SP-PUB", "SP-HISTORY", "SP-ALL", "SP-HR-B", "SP-FIN-B", "SP-HR-A"}

    async def go(bundle, _pool):
        q = " ".join(tokenize_ko("계약검증"))
        vec = fake_vec("계약검증")
        for who, want in expected_base.items():
            flt = _flt(who)
            kw_docs = {h.doc_id for h in await bundle.keyword.search(flt, q, 100)} & scope
            vec_docs = {h.doc_id for h in await bundle.vector.search(flt, vec, 100)} & scope
            assert kw_docs == want, f"keyword ACL mismatch for {who}: {kw_docs} != {want}"
            assert vec_docs == want, f"vector ACL mismatch for {who}: {vec_docs} != {want}"

    run_ports(go)


# 2. 현행 판만: 지난 판(chunk_history)·검수 대기·반려·종료일 지난 현행 판·포인터 없음 제외, 종료일 당일은 포함
def test_contract_02_current_active_version_only(run_ports):
    forbidden_docs = {"SP-EXPIRED", "SP-NOPTR", "SP-PENDING-VER", "SP-REJECTED-VER"}

    async def go(bundle, _pool):
        flt = _flt("admin_hr")
        kw = await bundle.keyword.search(flt, " ".join(tokenize_ko("계약검증")), 100)
        vec = await bundle.vector.search(flt, fake_vec("계약검증"), 100)
        for hits in (kw, vec):
            doc_ids = {h.doc_id for h in hits}
            chunk_ids = {h.chunk_id for h in hits}
            assert not (doc_ids & forbidden_docs)
            assert "SP-ALL" in doc_ids  # 종료일 == TODAY 는 현행
            assert "SP-HISTORY::v1.0::c001" in chunk_ids
            assert "SP-HISTORY::v0.9::c001" not in chunk_ids  # chunk_history 지난 판 제외

    run_ports(go)


# 3. 팩·참고 사례: 활성 팩 밖 제외, include_benchmark=False 면 benchmark 팩과 it_service 내 benchmark_reference 둘 다 제외
def test_contract_03_packs_and_benchmark_reference(run_ports):
    async def go(bundle, _pool):
        q, vec = " ".join(tokenize_ko("계약검증")), fake_vec("계약검증")
        off_flt = _flt("anon", include_benchmark=False)
        on_flt = _flt("anon", include_benchmark=True)
        for hits in (await bundle.keyword.search(off_flt, q, 100), await bundle.vector.search(off_flt, vec, 100)):
            docs = {h.doc_id for h in hits}
            assert not (docs & {"SP-ECO", "SP-BENCH-PACK", "SP-ITS-BENCH"})
        for hits in (await bundle.keyword.search(on_flt, q, 100), await bundle.vector.search(on_flt, vec, 100)):
            docs = {h.doc_id for h in hits}
            assert {"SP-BENCH-PACK", "SP-ITS-BENCH"} <= docs
            assert "SP-ECO" not in docs

    run_ports(go)


# 4. 거른 뒤 상위 K: 권한 밖 고득점 청크(HR 4개)가 있어도 비로그인 k=3 이 공개 청크 3개로 가득 참
def test_contract_04_filter_before_top_k(run_ports):
    async def go(bundle, _pool):
        q, vec = " ".join(tokenize_ko("상위케이")), fake_vec("상위케이")
        hr_kw = await bundle.keyword.search(_flt("hr"), q, 3)
        hr_vec = await bundle.vector.search(_flt("hr"), vec, 3)
        assert [h.doc_id for h in hr_kw] == ["SP-TOPK-PRIV"] * 3
        assert [h.doc_id for h in hr_vec] == ["SP-TOPK-PRIV"] * 3

        anon_kw = await bundle.keyword.search(_flt("anon"), q, 3)
        anon_vec = await bundle.vector.search(_flt("anon"), vec, 3)
        want = {"SP-TOPK-PUB-1", "SP-TOPK-PUB-2", "SP-TOPK-PUB-3"}
        assert len(anon_kw) == 3 and {h.doc_id for h in anon_kw} == want
        assert len(anon_vec) == 3 and {h.doc_id for h in anon_vec} == want

    run_ports(go)


# 5. 순서 고정: 동점이면 chunk_id 순, 같은 입력 두 번 실행 시 동일 순서
def test_contract_05_deterministic_tie_order(run_ports):
    async def go(bundle, _pool):
        flt = _flt("anon", doc_ids=("SP-TIE-A", "SP-TIE-B"))
        q, vec = " ".join(tokenize_ko("동점토큰 동일문장")), fake_vec("동점토큰 동일문장")
        kw1 = [h.chunk_id for h in await bundle.keyword.search(flt, q, 10)]
        kw2 = [h.chunk_id for h in await bundle.keyword.search(flt, q, 10)]
        vec1 = [h.chunk_id for h in await bundle.vector.search(flt, vec, 10)]
        vec2 = [h.chunk_id for h in await bundle.vector.search(flt, vec, 10)]
        assert kw1 == kw2 == ["SP-TIE-A::v1.0::c001", "SP-TIE-B::v1.0::c001"]
        assert vec1 == vec2 == ["SP-TIE-A::v1.0::c001", "SP-TIE-B::v1.0::c001"]

    run_ports(go)


# 6. 필터 범위: dept_filter·doc_types·doc_ids 는 축소만(검색·대표 청크·명제 모두, 열람 밖은 절대 열리지 않음)
def test_contract_06_narrowing_filters_only(run_ports):
    async def go(bundle, _pool):
        q, vec = " ".join(tokenize_ko("계약검증")), fake_vec("계약검증")
        # 비로그인이 HR 부서·HR 문서를 필터로 지목해도 0건(축소 전용, 열람 확대 금지)
        for flt in (_flt("anon", dept_filter=("HR",)), _flt("anon", doc_ids=("SP-HR-B", "SP-HR-A"))):
            assert await bundle.keyword.search(flt, q, 100) == []
            assert await bundle.vector.search(flt, vec, 100) == []
            assert await bundle.keyword.representative(flt, ["SP-HR-B", "SP-HR-A"], q) == []
            assert await bundle.graph.edges(flt) == []

        # HR 직원이 doc_types=('standard_template',) 로 좁히면 SP-ALL 만
        tmpl_flt = _flt("hr", doc_types=("standard_template",))
        assert {h.doc_id for h in await bundle.keyword.search(tmpl_flt, q, 100)} == {"SP-ALL"}
        assert {h.doc_id for h in await bundle.vector.search(tmpl_flt, vec, 100)} == {"SP-ALL"}
        assert [h.doc_id for h in await bundle.keyword.representative(tmpl_flt, ["SP-PUB", "SP-ALL", "SP-HR-B"], q)] == ["SP-ALL"]
        assert await bundle.graph.edges(tmpl_flt) == []  # SP-ALL 이 출처인 명제 없음

        # HR 직원이 dept_filter=('HR',) 로 좁히면 그래프 명제도 HR 출처 명제만
        hr_edges = await bundle.graph.edges(_flt("hr", dept_filter=("HR",)))
        assert [(e.source_doc_id, e.subject_key, e.object_key) for e in hr_edges] == [("SP-HR-B", "SP-ALL", "SP-HR-B")]

    run_ports(go)


# 7. 법령: 경계일(시행 당일·종료 당일 포함, 미래·과거·scheduled·repealed 제외), 동점 law_chunk_id 순, 빈 질의 빈 목록
def test_contract_07_law_index_boundaries_ties_and_empty(run_ports):
    async def go(bundle, _pool):
        q = " ".join(tokenize_ko("시행경계표지"))
        kw = await bundle.laws.keyword(TODAY, q, 100)
        vec = await bundle.laws.vector(TODAY, fake_vec("시행경계표지"), 100)
        assert {r.doc_code for r in kw} == {"LAW-SP-START", "LAW-SP-END"}
        assert {r.doc_code for r in vec} == {"LAW-SP-START", "LAW-SP-END", "LAW-SP-TIE-A", "LAW-SP-TIE-B"}
        assert all(r.bm25 is not None and r.distance is None for r in kw)
        assert all(r.distance is not None and r.bm25 is None for r in vec)

        tie_q = " ".join(tokenize_ko("동점조항 동일내용"))
        tie_kw = await bundle.laws.keyword(TODAY, tie_q, 10)
        tie_vec = await bundle.laws.vector(TODAY, fake_vec("동점조항 동일내용"), 2)
        assert [r.chunk_id for r in tie_kw] == ["LAW-SP-TIE-A::v1::c001", "LAW-SP-TIE-B::v1::c001"]
        assert [r.chunk_id for r in tie_vec] == ["LAW-SP-TIE-A::v1::c001", "LAW-SP-TIE-B::v1::c001"]

        assert await bundle.laws.keyword(TODAY, "", 10) == []
        assert await bundle.laws.keyword(TODAY, "   ", 10) == []

    run_ports(go)


# 8. 그래프: 출처 문서 현행·열람 + 승인·활성 + 근거 판 일치(또는 NULL), source_doc_id·evidence_version_id 채워짐
def test_contract_08_graph_store_sources_evidence_and_fields(run_ports, ports_env):
    v = ports_env["versions"]

    async def go(bundle, _pool):
        anon_edges = await bundle.graph.edges(_flt("anon"))
        assert sorted((e.relation_type, e.subject_key, e.object_key, e.source_doc_id, e.evidence_version_id) for e in anon_edges) == [
            ("precedes", "SP-PUB", "SP-ALL", "SP-PUB", v["SP-PUB"]["v1.0"]),
            ("requiresForm", "SP-PUB", "SP-ALL", "SP-PUB", None),
        ]
        hr_edges = await bundle.graph.edges(_flt("hr"))
        assert sorted((e.relation_type, e.subject_key, e.object_key, e.source_doc_id, e.evidence_version_id) for e in hr_edges) == [
            ("precedes", "SP-ALL", "SP-HR-B", "SP-HR-B", v["SP-HR-B"]["v1.0"]),
            ("precedes", "SP-PUB", "SP-ALL", "SP-PUB", v["SP-PUB"]["v1.0"]),
            ("requiresForm", "SP-PUB", "SP-ALL", "SP-PUB", None),
        ]

    run_ports(go)


# 9. 검색 통계: 팩·열람 무관 현행 청크 전체의 N 과 토큰별 청크 빈도(chunk_history·종료·미현행 제외)
def test_contract_09_term_stats_current_chunks_only(run_ports, ports_env):
    async def go(bundle, _pool):
        stats = await bundle.keyword.term_stats(TODAY)
        assert stats.n == ports_env["expected_n"]
        assert stats.df == ports_env["expected_df"]

    run_ports(go)


# 10. 대표 청크: 열람·현행 통과 문서만 문서당 1개 doc_id 순, 불일치 시 첫 청크 + bm25=None, 빈 질의도 동일 규칙
def test_contract_10_representative_chunk_and_empty_query(run_ports):
    async def go(bundle, _pool):
        flt = _flt("anon")
        req = ["SP-REP-Z", "SP-REP-A", "SP-HR-B", "SP-EXPIRED", "NO-SUCH"]
        matched = await bundle.keyword.representative(flt, req, " ".join(tokenize_ko("특화어휘")))
        assert [(h.doc_id, h.chunk_id, h.bm25 is None) for h in matched] == [
            ("SP-REP-A", "SP-REP-A::v1.0::c001", True),
            ("SP-REP-Z", "SP-REP-Z::v1.0::c002", False),
        ]
        assert matched[1].bm25 > 0

        for empty in ("", "   "):
            first_only = await bundle.keyword.representative(flt, req, empty)
            assert [(h.doc_id, h.chunk_id, h.bm25) for h in first_only] == [
                ("SP-REP-A", "SP-REP-A::v1.0::c001", None),
                ("SP-REP-Z", "SP-REP-Z::v1.0::c001", None),
            ]

    run_ports(go)


# 11. 채우기 재확인(엔진·저장소): 오염된 가짜 검색·그래프 어댑터가 권한 밖·지난 판·종료·없는 ID 를 섞어도 모두 차단
def test_contract_11_hydration_and_edge_source_reverification(run_ports, ports_env):
    v = ports_env["versions"]

    class PoisonedKeyword:
        async def search(self, flt, query, k):
            return [
                KeywordHit("SP-HR-A::v1.0::c001", "SP-HR-A", 9.9),         # 권한 밖(A급)
                KeywordHit("SP-HISTORY::v0.9::c001", "SP-HISTORY", 8.8),   # chunk_history 지난 판
                KeywordHit("SP-EXPIRED::v1.0::c001", "SP-EXPIRED", 7.7),   # 종료일 지난 판
                KeywordHit("NO-SUCH::v1.0::c001", "NO-SUCH", 6.6),         # 없는 chunk_id
                KeywordHit("SP-PUB::v1.0::c001", "SP-PUB", 1.5),           # 정상 공개 청크
            ]

        async def representative(self, flt, doc_ids, query):
            return [
                KeywordHit("SP-HR-B::v1.0::c001", "SP-HR-B", 5.0),         # 권한 밖 대표 청크
                KeywordHit("SP-PUB::v1.0::c001", "SP-PUB", 1.5),
            ]

        async def term_stats(self, today):
            raise AssertionError

    class PoisonedVector:
        async def search(self, flt, vec, k):
            return [
                VectorHit("SP-HR-B::v1.0::c001", "SP-HR-B", 0.001),        # 권한 밖 고점수(코사인 0.999)
                VectorHit("SP-HISTORY::v0.9::c001", "SP-HISTORY", 0.01),   # chunk_history
                VectorHit("SP-EXPIRED::v1.0::c001", "SP-EXPIRED", 0.02),   # 종료 판
                VectorHit("NO-SUCH::v1.0::c001", "NO-SUCH", 0.03),         # 없는 ID
                VectorHit("SP-PUB::v1.0::c001", "SP-PUB", 0.4),            # 정상(코사인 0.6)
            ]

    class PoisonedGraph:
        async def edges(self, flt):
            return [
                GraphEdge("precedes", "SP-PUB", "SP-HISTORY", None, "SP-PUB", v["SP-PUB"]["v1.0"]),          # 정상
                GraphEdge("requiresForm", "SP-HISTORY", "SP-PUB", None, "SP-PUB", None),                     # 근거 판 NULL 통과
                GraphEdge("precedes", "SP-PUB", "SP-HR-B", None, "SP-HR-B", v["SP-HR-B"]["v1.0"]),           # 출처 권한 밖
                GraphEdge("precedes", "SP-PUB", "SP-TIE-A", None, "SP-HISTORY", v["SP-HISTORY"]["v0.9"]),    # 근거 판 불일치
                GraphEdge("precedes", "SP-PUB", "SP-TIE-B", None, "SP-EXPIRED", v["SP-EXPIRED"]["v1.0"]),    # 출처 종료 판
            ]

    async def go(bundle, _pool):
        eng = KnowledgeEngine(PoisonedKeyword(), PoisonedVector(), bundle.laws, PoisonedGraph(),
                              bundle.store, FakeEmbedder(), _cfg())
        res = await eng.retrieve(RetrievalQuery("계약검증", strategy="graph_hybrid"), ACTORS["anon"], today=TODAY)
        assert [c.chunk_id for c in res.chunks] == ["SP-PUB::v1.0::c001"]
        ch = res.chunks[0]
        assert ch.keyword_rank == 1 and ch.graph_rank == 1
        assert math.isclose(ch.rrf, 3 / 61)  # 3채널 모두 남은 1위만으로 계산
        assert math.isclose(res.vector_top1_cosine, 0.6)  # 권한 밖 0.999 가 아닌 남은 1위 0.6
        assert (res.trace.keyword_hits, res.trace.vector_hits, res.trace.graph_hits) == (1, 1, 1)

        # procedure_graph 에서도 출처 권한 밖·근거 판 불일치·출처 종료 명제가 모두 차단됨
        items = await eng.procedure_graph(["SP-PUB"], ACTORS["anon"], today=TODAY)
        assert len(items) == 1
        next_steps = items[0].meta["next_steps"]
        assert [(s["doc_id"], s.get("required_form_id")) for s in next_steps] == [("SP-HISTORY", "SP-PUB")]

    run_ports(go)


# 12. 이전 자료 검색: 이중 ACL·A급 배제·반려 배제·as_of_date·beyond_title·원문 폴백·today 경계
def test_contract_12_archive_search(run_ports):
    async def go(bundle, _pool):
        req = ArchiveSearchRequest(query="아카이브계약", limit=20)
        hr_res = await bundle.archive.search(req, ACTORS["hr"], "arch-hr", today=TODAY)
        fin_res = await bundle.archive.search(req, ACTORS["fin"], "arch-fin", today=TODAY)
        admin_hr_res = await bundle.archive.search(req, ACTORS["admin_hr"], "arch-adm", today=TODAY)

        hr_pairs = {(h.doc_id, h.doc_version) for h in hr_res.results}
        fin_pairs = {(h.doc_id, h.doc_version) for h in fin_res.results}
        admin_hr_pairs = {(h.doc_id, h.doc_version) for h in admin_hr_res.results}

        # 정상 지난 판(청크 경로) + 청크 없는 지난 판(원문 폴백) + 종료 당일 현행 판
        assert {("SP-ARC-OK", "v1.0"), ("SP-ARC-CHUNKLESS", "v1.0"), ("SP-ARC-EXPIRE-DAY", "v2.0")} <= fin_pairs
        # 이중 ACL: 문서 문(ALL_EMP)은 통과해도 판 머리말(HR)에서 FIN 차단, HR·ADMIN 통과
        assert ("SP-ARC-DUAL-ACL", "v1.0") in hr_pairs and ("SP-ARC-DUAL-ACL", "v1.0") in admin_hr_pairs
        assert ("SP-ARC-DUAL-ACL", "v1.0") not in fin_pairs
        # 현행·과거 A급은 본인 부서 HR·소속 ADMIN 에게도 배제; 반려 판·제목만 일치(beyond_title)도 배제
        excluded = {"SP-ARC-CURR-A", "SP-ARC-PAST-A", "SP-ARC-REJ", "SP-ARC-TITLE-ONLY"}
        for pairs in (hr_pairs, fin_pairs, admin_hr_pairs):
            assert not ({doc_id for doc_id, _ in pairs} & excluded)

        # as_of_date: 2024-06-01 은 v1.0(2024) 만, 2025-06-01 은 v2.0(2025~) 만
        y2024 = await bundle.archive.search(ArchiveSearchRequest(query="아카이브계약", as_of_date="2024-06-01", limit=20),
                                            ACTORS["fin"], "arch-2024", today=TODAY)
        y2025 = await bundle.archive.search(ArchiveSearchRequest(query="아카이브계약", as_of_date="2025-06-01", limit=20),
                                            ACTORS["fin"], "arch-2025", today=TODAY)
        assert {(h.doc_id, h.doc_version) for h in y2024.results} == {("SP-ARC-OK", "v1.0"), ("SP-ARC-CHUNKLESS", "v1.0")}
        assert {(h.doc_id, h.doc_version) for h in y2025.results} == {("SP-ARC-EXPIRE-DAY", "v2.0")}

        # today 경계: 다음 날(TOMORROW)에는 종료일(TODAY) 지난 SP-ARC-EXPIRE-DAY 가 빠짐
        after = await bundle.archive.search(req, ACTORS["fin"], "arch-after", today=TOMORROW)
        assert "SP-ARC-EXPIRE-DAY" not in {h.doc_id for h in after.results}

    run_ports(go)


# 13. 장애 격리: 법령 어댑터가 IndexUnavailable 을 올리면 사내 결과는 그대로, 관련 법령만 빈 목록
def test_contract_13_law_index_unavailable_isolation(run_ports):
    class FailingLaws:
        async def keyword(self, today, query, k):
            raise IndexUnavailable("law keyword index down")

        async def vector(self, today, vector, k):
            raise IndexUnavailable("law vector index down")

    async def go(bundle, _pool):
        q = RetrievalQuery("계약검증", with_laws=True)
        normal = await bundle.engine.retrieve(q, ACTORS["hr"], today=TODAY)
        degraded_eng = KnowledgeEngine(bundle.keyword, bundle.vector, FailingLaws(), bundle.graph,
                                       bundle.store, FakeEmbedder(), _cfg())
        degraded = await degraded_eng.retrieve(q, ACTORS["hr"], today=TODAY)
        assert [c.chunk_id for c in degraded.chunks] == [c.chunk_id for c in normal.chunks] and degraded.chunks
        assert degraded.related_laws == []
        assert degraded.status == Status()

    run_ports(go)
