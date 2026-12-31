"""검색 포트 6종 · 원본 저장소 재확인 계약 시험 13종(검색 포트·어댑터 구현 계획 5절).

어댑터 조립 함수(`adapter_factory`)를 매개변수로 받아 돌립니다. 새 검색 엔진 어댑터를 붙일 때
이 파일의 `adapter_factory` 에 조립 함수를 더해 같은 13개 불변식을 검증합니다.
DB 환경 변수(`RAG_TEST_DATABASE_URL` · `RAG_INIT_SQL`)가 없으면 다른 통합 시험처럼 건너뜁니다.
"""
import asyncio
from contextlib import asynccontextmanager
import json
import logging
import math
import os
from types import SimpleNamespace
import uuid
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

import asyncpg
from fakes import TUNING, settings_snapshot, tuned
import httpx
import pytest
from integration_common import FakeEmbedder, fake_vec

from readers import default_reader
from rag_api.adapters.qa import run_qa
from rag_api.adapters.search import run_search
from rag_api.auth.context import AuthContext
from rag_api.contracts.qa import QARequest
from rag_api.contracts.search import ArchiveSearchRequest, SearchRequest
from rag_api.knowledge_engine.acl import access_filter, active_packs, predicate, render
from rag_api.knowledge_engine.age_backend import AgeGraphStore, FallbackGraphStore, verify_age_ready
from rag_api.knowledge_engine.engine import KnowledgeEngine
from rag_api.knowledge_engine.pg_backend import KEYWORD_SQL, DocumentStore, PgKeywordIndex, build_pg_search, build_search
from rag_api.knowledge_engine.ports import ArchiveQuery, GraphEdge, IndexUnavailable, KeywordHit, VectorHit
from rag_api.knowledge_engine.types import GraphQuery, RetrievalQuery, Status
from rag_api.rules import values as rules_mod
from rag_api.settings import ontology
from rag_api.settings.departments import QADepartments
from rag_api.shared.config import Config
from rag_shared.errors import ApiError
from rag_shared.policy.protection import Gate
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
    "hr_manager": _user("ACTIVE", "HR", "DEPT_MANAGER"),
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

    # 8. 그래프 명제 (assertion_id 를 이름별로 기록해 계약 #11·#14 에서 실제 DB ID 로 검증)
    assertion_ids: dict[str, uuid.UUID] = {}

    async def add_assertion(tag, rel, sub, obj, src, ev_id, st, active, cond=None):
        aid = await conn.fetchval(
            "INSERT INTO knowledge_assertion (relation_type, subject_key, subject_name, object_key, object_name,"
            " condition_json, source_doc_id, evidence_version_id, security_level, allowed_depts, status, is_active)"
            " VALUES ($1, $2, $2, $3, $3, $4::jsonb, $5, $6, 'D', '{PUBLIC}', $7, $8) RETURNING assertion_id",
            rel, sub, obj, json.dumps(cond or {}), src, ev_id, st, active,
        )
        assertion_ids[tag] = aid
        return aid

    await add_assertion("pub_all", "precedes", "SP-PUB", "SP-ALL", "SP-PUB", versions["SP-PUB"]["v1.0"], "approved", True)
    await add_assertion("pub_form", "requiresForm", "SP-PUB", "SP-ALL", "SP-PUB", None, "approved", True)
    await add_assertion("all_hr", "precedes", "SP-ALL", "SP-HR-B", "SP-HR-B", versions["SP-HR-B"]["v1.0"], "approved", True)
    await add_assertion("stale_ev", "precedes", "SP-PUB", "SP-HISTORY", "SP-HISTORY", versions["SP-HISTORY"]["v0.9"], "approved", True)
    await add_assertion("candidate", "precedes", "SP-PUB", "SP-FIN-B", "SP-PUB", versions["SP-PUB"]["v1.0"], "candidate", True)
    await add_assertion("revoked", "precedes", "SP-PUB", "SP-HR-A", "SP-PUB", versions["SP-PUB"]["v1.0"], "revoked", True)
    await add_assertion("inactive", "precedes", "SP-PUB", "SP-ECO", "SP-PUB", versions["SP-PUB"]["v1.0"], "approved", False)
    await add_assertion("expired_src", "precedes", "SP-EXPIRED", "SP-PUB", "SP-EXPIRED", versions["SP-EXPIRED"]["v1.0"], "approved", True)

    # 11·14. 추가 정상 명제(SP-PUB → SP-HISTORY, SP-HISTORY 서식 SP-PUB)
    await add_assertion("pub_hist_ok", "precedes", "SP-PUB", "SP-HISTORY", "SP-PUB", versions["SP-PUB"]["v1.0"], "approved", True)
    await add_assertion("hist_form_ok", "requiresForm", "SP-HISTORY", "SP-PUB", "SP-PUB", None, "approved", True)

    # 15. 관계 분리(PRECEDES · REQUIRES_FORM · CONFLICTS_WITH) — 그래프 전용(chunk 0행으로 기존 HNSW·term_stats 불변)
    for d, t in (
        ("C15-A", "관계분리 시작"),
        ("C15-B", "관계분리 중간"),
        ("C15-C", "관계분리 끝"),
        ("C15-F1", "관계분리 서식"),
        ("C15-AFTER-FORM", "관계분리 서식뒤"),
        ("C15-CONF1", "관계분리 충돌하나"),
        ("C15-CONF2", "관계분리 충돌둘"),
    ):
        await add(d, title=t, level="D", allowed_depts=["PUBLIC"], chunks=[])
    await add_assertion("c15_ab", "precedes", "C15-A", "C15-B", "C15-A", versions["C15-A"]["v1.0"], "approved", True)
    await add_assertion("c15_bc", "precedes", "C15-B", "C15-C", "C15-B", versions["C15-B"]["v1.0"], "approved", True)
    await add_assertion("c15_bf1", "requiresForm", "C15-B", "C15-F1", "C15-B", versions["C15-B"]["v1.0"], "approved", True)
    await add_assertion("c15_f1_after", "precedes", "C15-F1", "C15-AFTER-FORM", "C15-F1", versions["C15-F1"]["v1.0"], "approved", True)
    await add_assertion("c15_conf1", "conflictsWith", "C15-A", "C15-CONF1", "C15-A", None, "approved", True,
                        cond={"clause_pair": "제1조 vs 제2조", "priority_rule": "세칙 우선"})
    await add_assertion("c15_conf2", "conflictsWith", "C15-CONF1", "C15-CONF2", "C15-CONF1", None, "approved", True,
                        cond={"clause_pair": "제2조 vs 제3조", "priority_rule": "연쇄금지"})

    # 16. 예산 · 순환 · 배치 공정 예산 · 충돌 우선 확보 — 그래프 전용(chunk 0행)
    for d in ("C16-CYC1", "C16-CYC2", "C16-H0", "C16-H1", "C16-H2", "C16-S1", "C16-S1-CONF", "C16-S2", "C16-S2-N1",
              *(f"C16-S1-N{i}" for i in range(1, 7))):
        await add(d, title=f"예산문서 {d}", level="D", allowed_depts=["PUBLIC"], chunks=[])
    await add_assertion("c16_c12", "precedes", "C16-CYC1", "C16-CYC2", "C16-CYC1", versions["C16-CYC1"]["v1.0"], "approved", True)
    await add_assertion("c16_c21", "precedes", "C16-CYC2", "C16-CYC1", "C16-CYC2", versions["C16-CYC2"]["v1.0"], "approved", True)
    await add_assertion("c16_h01", "precedes", "C16-H0", "C16-H1", "C16-H0", versions["C16-H0"]["v1.0"], "approved", True)
    await add_assertion("c16_h12", "precedes", "C16-H1", "C16-H2", "C16-H1", versions["C16-H1"]["v1.0"], "approved", True)
    for i in range(1, 7):
        await add_assertion(f"c16_s1_{i}", "precedes", "C16-S1", f"C16-S1-N{i}", "C16-S1", versions["C16-S1"]["v1.0"], "approved", True)
    await add_assertion("c16_s1_conf", "conflictsWith", "C16-S1", "C16-S1-CONF", "C16-S1", None, "approved", True,
                        cond={"clause_pair": "제1조 vs 제9조", "priority_rule": "충돌 우선"})
    await add_assertion("c16_s2_1", "precedes", "C16-S2", "C16-S2-N1", "C16-S2", versions["C16-S2"]["v1.0"], "approved", True)

    # 17. 경로 단위 ACL: 비권한 중간 정점 경유 차단 + 폐기 리프 비확장 + 다중 씨앗/단일 씨앗 양방향 재연결 차단
    await add("C17-PUB", title="경로공개 시작", level="D", allowed_depts=["PUBLIC"], chunks=[])
    await add("C17-HR", title="경로인사 중간", level="B", allowed_depts=["HR"], pack="it_service", dept_owner="HR", chunks=[])
    await add("C17-TARGET", title="경로도착 공개", level="D", allowed_depts=["PUBLIC"], chunks=[])
    await add("C17-RETIRED", title="경로폐기 리프", level="D", allowed_depts=["PUBLIC"], effective_to=YESTERDAY, chunks=[])
    await add("C17-AFTER-RET", title="경로폐기 뒤문서", level="D", allowed_depts=["PUBLIC"], chunks=[])
    await add("C17-BI-A", title="양방향 시작", level="D", allowed_depts=["PUBLIC"], chunks=[])
    await add("C17-BI-B", title="양방향 선행", level="D", allowed_depts=["PUBLIC"], chunks=[])
    await add("C17-BI-HR", title="양방향 비권한", level="B", allowed_depts=["HR"], pack="it_service", dept_owner="HR", chunks=[])
    await add_assertion("c17_pub_hr", "precedes", "C17-PUB", "C17-HR", "C17-PUB", versions["C17-PUB"]["v1.0"], "approved", True)
    await add_assertion("c17_hr_tgt", "precedes", "C17-HR", "C17-TARGET", "C17-TARGET", versions["C17-TARGET"]["v1.0"], "approved", True)
    await add_assertion("c17_pub_ret", "precedes", "C17-PUB", "C17-RETIRED", "C17-PUB", versions["C17-PUB"]["v1.0"], "approved", True)
    await add_assertion("c17_ret_after", "precedes", "C17-RETIRED", "C17-AFTER-RET", "C17-PUB", versions["C17-PUB"]["v1.0"], "approved", True)
    await add_assertion("c17_bi_a_hr", "precedes", "C17-BI-A", "C17-BI-HR", "C17-BI-A", versions["C17-BI-A"]["v1.0"], "approved", True)
    await add_assertion("c17_bi_b_a", "precedes", "C17-BI-B", "C17-BI-A", "C17-BI-B", versions["C17-BI-B"]["v1.0"], "approved", True)
    await add_assertion("c17_bi_hr_b", "precedes", "C17-BI-HR", "C17-BI-B", "C17-BI-B", versions["C17-BI-B"]["v1.0"], "approved", True)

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
    return {"versions": versions, "assertion_ids": assertion_ids,
            "expected_n": len(current_texts), "expected_df": dict(expected_df)}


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
                bundle = adapter_factory(pool, embedder or FakeEmbedder(), config or _cfg(), waits=False)
                return await fn(bundle, pool)
            finally:
                await pool.close()
        return asyncio.run(go())
    return _run


def _flt(who: str, *, include_benchmark: bool = False, today: date = TODAY,
         dept_filter=(), doc_types=(), doc_ids=()):
    ctx = ACTORS[who]
    return access_filter(default_reader(ctx), active_packs(ctx, include_benchmark), today,
                         dept_filter=dept_filter, doc_types=doc_types, doc_ids=doc_ids, gate=Gate.READ)


# 1. 열람: 부서 B급·소속 밖 A급·비로그인·승인 전(PENDING·REVISION_REQ·REJECTED)·시스템·ADMIN
def test_contract_01_acl_isolation(run_ports):
    expected_base = {
        "anon": {"SP-PUB", "SP-HISTORY"},
        "pending": {"SP-PUB", "SP-HISTORY"},
        "revision": {"SP-PUB", "SP-HISTORY"},
        "rejected": {"SP-PUB", "SP-HISTORY"},
        "system": {"SP-PUB", "SP-HISTORY", "SP-ALL"},
        "hr": {"SP-PUB", "SP-HISTORY", "SP-ALL", "SP-HR-B"},  # 사원은 자기 부서 A급도 못 봄
        "hr_manager": {"SP-PUB", "SP-HISTORY", "SP-ALL", "SP-HR-B", "SP-HR-A"},
        "fin": {"SP-PUB", "SP-HISTORY", "SP-ALL", "SP-FIN-B"},
        "admin_ops": {"SP-PUB", "SP-HISTORY", "SP-ALL"},  # OPS 소속 ADMIN: 다른 부서 B · A급 제외(12-31 사용자)
        "admin_hr": {"SP-PUB", "SP-HISTORY", "SP-ALL", "SP-HR-B"},  # HR 소속 ADMIN: 기본값에서 자기 부서 A급 · 다른 부서 B급 제외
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
            assert await bundle.graph.step_edges(flt, ["SP-PUB", "SP-ALL"], relation_type="precedes", direction="out", limit=100) == []

        # HR 직원이 doc_types=('standard_template',) 로 좁히면 SP-ALL 만
        tmpl_flt = _flt("hr", doc_types=("standard_template",))
        assert {h.doc_id for h in await bundle.keyword.search(tmpl_flt, q, 100)} == {"SP-ALL"}
        assert {h.doc_id for h in await bundle.vector.search(tmpl_flt, vec, 100)} == {"SP-ALL"}
        assert [h.doc_id for h in await bundle.keyword.representative(tmpl_flt, ["SP-PUB", "SP-ALL", "SP-HR-B"], q)] == ["SP-ALL"]
        assert await bundle.graph.step_edges(tmpl_flt, ["SP-PUB", "SP-ALL"], relation_type="precedes", direction="out", limit=100) == []  # SP-ALL 이 출처인 명제 없음

        # HR 직원이 dept_filter=('HR',) 로 좁히면 그래프 명제도 HR 출처 명제만
        hr_edges = await bundle.graph.step_edges(_flt("hr", dept_filter=("HR",)), ["SP-ALL"], relation_type="precedes", direction="out", limit=100)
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


# 8. 그래프 step_edges: 출처 문서 현행·열람 + 승인·활성 + 근거 판 일치(또는 NULL), assertion_id·source_doc_id·evidence_version_id 채워짐
def test_contract_08_graph_store_sources_evidence_and_fields(run_ports, ports_env):
    v = ports_env["versions"]
    aids = ports_env["assertion_ids"]

    async def go(bundle, _pool):
        anon_prec = await bundle.graph.step_edges(_flt("anon"), ["SP-PUB", "SP-ALL"], relation_type="precedes", direction="out", limit=100)
        anon_form = await bundle.graph.step_edges(_flt("anon"), ["SP-PUB"], relation_type="requiresForm", direction="out", limit=100)
        assert sorted((e.assertion_id, e.relation_type, e.subject_key, e.object_key, e.source_doc_id, e.evidence_version_id) for e in (*anon_prec, *anon_form)) == sorted([
            (aids["pub_all"], "precedes", "SP-PUB", "SP-ALL", "SP-PUB", v["SP-PUB"]["v1.0"]),
            (aids["pub_hist_ok"], "precedes", "SP-PUB", "SP-HISTORY", "SP-PUB", v["SP-PUB"]["v1.0"]),
            (aids["pub_form"], "requiresForm", "SP-PUB", "SP-ALL", "SP-PUB", None),
        ])
        hr_prec = await bundle.graph.step_edges(_flt("hr"), ["SP-PUB", "SP-ALL"], relation_type="precedes", direction="out", limit=100)
        hr_in = await bundle.graph.step_edges(_flt("hr"), ["SP-HR-B"], relation_type="precedes", direction="in", limit=100)
        assert [(e.assertion_id, e.subject_key, e.object_key, e.source_doc_id) for e in hr_in] == [
            (aids["all_hr"], "SP-ALL", "SP-HR-B", "SP-HR-B")
        ]
        assert {e.assertion_id for e in hr_prec} == {aids["pub_all"], aids["pub_hist_ok"], aids["all_hr"]}
        assert all(isinstance(e.assertion_id, uuid.UUID) for e in hr_prec)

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


# 11. 채우기 재확인(엔진·저장소): 오염된 가짜 검색·그래프 어댑터가 권한 밖·지난 판·종료·없는 ID·철회·비활성·assertion_id=None 을 섞어도 모두 차단
def test_contract_11_hydration_and_edge_source_reverification(run_ports, ports_env):
    v = ports_env["versions"]
    aids = ports_env["assertion_ids"]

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
        async def step_edges(self, flt, frontier, *, relation_type, direction, limit):
            all_edges = [
                GraphEdge("precedes", "SP-PUB", "SP-HISTORY", None, "SP-PUB", v["SP-PUB"]["v1.0"], aids["pub_hist_ok"]),  # 정상
                GraphEdge("requiresForm", "SP-HISTORY", "SP-PUB", None, "SP-PUB", None, aids["hist_form_ok"]),            # 근거 판 NULL 통과
                GraphEdge("precedes", "SP-PUB", "SP-HR-B", None, "SP-HR-B", v["SP-HR-B"]["v1.0"], aids["all_hr"]),        # 출처 권한 밖
                GraphEdge("precedes", "SP-PUB", "SP-TIE-A", None, "SP-HISTORY", v["SP-HISTORY"]["v0.9"], aids["stale_ev"]),  # 근거 판 불일치
                GraphEdge("precedes", "SP-PUB", "SP-TIE-B", None, "SP-EXPIRED", v["SP-EXPIRED"]["v1.0"], aids["expired_src"]),  # 출처 종료 판
                GraphEdge("precedes", "SP-PUB", "SP-HR-A", None, "SP-PUB", v["SP-PUB"]["v1.0"], aids["revoked"]),         # 철회 명제
                GraphEdge("precedes", "SP-PUB", "SP-ECO", None, "SP-PUB", v["SP-PUB"]["v1.0"], aids["inactive"]),         # 비활성 명제
                GraphEdge("precedes", "SP-PUB", "SP-TIE-A", None, "SP-PUB", v["SP-PUB"]["v1.0"], None),                   # assertion_id 없음
            ]
            fset = set(frontier)
            return [
                e for e in all_edges
                if e.relation_type == relation_type
                and ((e.subject_key in fset) if direction == "out" else (e.object_key in fset))
            ][:limit]

    async def go(bundle, _pool):
        eng = KnowledgeEngine(PoisonedKeyword(), PoisonedVector(), bundle.laws, PoisonedGraph(),
                              bundle.store, FakeEmbedder(), _cfg(), waits=False)
        res = await eng.retrieve(RetrievalQuery("계약검증", strategy="graph_hybrid", gate=Gate.READ, tuning=TUNING), default_reader(ACTORS["anon"]), today=TODAY)
        assert [c.chunk_id for c in res.chunks] == ["SP-PUB::v1.0::c001"]
        ch = res.chunks[0]
        assert ch.keyword_rank == 1 and ch.graph_rank == 1
        assert math.isclose(ch.rrf, 3 / 61)  # 3채널 모두 남은 1위만으로 계산
        assert math.isclose(res.vector_top1_cosine, 0.6)  # 권한 밖 0.999 가 아닌 남은 1위 0.6
        assert (res.trace.keyword_hits, res.trace.vector_hits, res.trace.graph_hits) == (1, 1, 1)

        # procedure_graph 에서도 철회·비활성·출처 권한 밖·근거 판 불일치·출처 종료·assertion_id=None 모두 차단됨
        items = await eng.procedure_graph(GraphQuery(["SP-PUB"], gate=Gate.READ, hops=5), default_reader(ACTORS["anon"]), today=TODAY)
        assert len(items) == 1
        next_steps = items[0].meta["next_steps"]
        assert [(s["doc_id"], s.get("required_form_id")) for s in next_steps] == [("SP-HISTORY", "SP-PUB")]

    run_ports(go)


# 12. 이전 자료 검색: 이중 ACL·A급 배제·반려 배제·as_of_date·beyond_title·원문 폴백·today 경계
def test_contract_12_archive_search(run_ports):
    async def go(bundle, _pool):
        req = ArchiveSearchRequest(query="아카이브계약", limit=20)
        hr_res = await bundle.archive.search(ArchiveQuery(req, "arch-hr", tuning=TUNING, today=TODAY), default_reader(ACTORS["hr"]))
        fin_res = await bundle.archive.search(ArchiveQuery(req, "arch-fin", tuning=TUNING, today=TODAY), default_reader(ACTORS["fin"]))
        admin_hr_res = await bundle.archive.search(ArchiveQuery(req, "arch-adm", tuning=TUNING, today=TODAY), default_reader(ACTORS["admin_hr"]))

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
        y2024 = await bundle.archive.search(ArchiveQuery(ArchiveSearchRequest(query="아카이브계약", as_of_date="2024-06-01", limit=20), "arch-2024", tuning=TUNING, today=TODAY),
                                            default_reader(ACTORS["fin"]))
        y2025 = await bundle.archive.search(ArchiveQuery(ArchiveSearchRequest(query="아카이브계약", as_of_date="2025-06-01", limit=20), "arch-2025", tuning=TUNING, today=TODAY),
                                            default_reader(ACTORS["fin"]))
        assert {(h.doc_id, h.doc_version) for h in y2024.results} == {("SP-ARC-OK", "v1.0"), ("SP-ARC-CHUNKLESS", "v1.0")}
        assert {(h.doc_id, h.doc_version) for h in y2025.results} == {("SP-ARC-EXPIRE-DAY", "v2.0")}

        # today 경계: 다음 날(TOMORROW)에는 종료일(TODAY) 지난 SP-ARC-EXPIRE-DAY 가 빠짐
        after = await bundle.archive.search(ArchiveQuery(req, "arch-after", tuning=TUNING, today=TOMORROW), default_reader(ACTORS["fin"]))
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
        q = RetrievalQuery("계약검증", law_min=0.21, gate=Gate.READ, tuning=TUNING)
        normal = await bundle.engine.retrieve(q, default_reader(ACTORS["hr"]), today=TODAY)
        degraded_eng = KnowledgeEngine(bundle.keyword, bundle.vector, FailingLaws(), bundle.graph,
                                       bundle.store, FakeEmbedder(), _cfg(), waits=False)
        degraded = await degraded_eng.retrieve(q, default_reader(ACTORS["hr"]), today=TODAY)
        assert [c.chunk_id for c in degraded.chunks] == [c.chunk_id for c in normal.chunks] and degraded.chunks
        assert degraded.related_laws == []
        assert degraded.status == Status()

    run_ports(go)


# 14. P0-3: assertion_id 기반 PG 원본 직접 검증(철회·비활성·후보·A급·필드변조·assertion_id=None 차단)
def test_contract_14_verify_assertions_blocks_revoked_inactive_grade_a_forged_and_none(run_ports, ports_env):
    aids = ports_env["assertion_ids"]

    class ForgingGraph:
        async def step_edges(self, flt, frontier, *, relation_type, direction, limit):
            if relation_type == "precedes" and direction == "out" and "SP-PUB" in frontier:
                return [
                    # 정상 ID 이지만 object_key 를 SP-TIE-A 로 위조 → PG 권위 값(SP-HISTORY)으로 복원되어야 함
                    GraphEdge("precedes", "SP-PUB", "SP-TIE-A", None, "SP-PUB", None, aids["pub_hist_ok"]),
                    # 철회·비활성·후보·없는 UUID·None 은 모두 즉시 차단
                    GraphEdge("precedes", "SP-PUB", "SP-HR-A", None, "SP-PUB", None, aids["revoked"]),
                    GraphEdge("precedes", "SP-PUB", "SP-ECO", None, "SP-PUB", None, aids["inactive"]),
                    GraphEdge("precedes", "SP-PUB", "SP-FIN-B", None, "SP-PUB", None, aids["candidate"]),
                    GraphEdge("precedes", "SP-PUB", "SP-TIE-B", None, "SP-PUB", None, uuid.uuid4()),
                    GraphEdge("precedes", "SP-PUB", "SP-TIE-B", None, "SP-PUB", None, None),
                ]
            if relation_type == "conflictsWith" and direction == "out" and "C15-A" in frontier:
                # 정상 충돌 ID 의 cond(priority_rule) 를 위조 → PG 원본의 "세칙 우선" 으로 채택
                return [
                    GraphEdge("conflictsWith", "C15-A", "C15-CONF1",
                              json.dumps({"clause_pair": "위조", "priority_rule": "위조"}),
                              "C15-A", None, aids["c15_conf1"]),
                ]
            return []

    async def go(bundle, _pool):
        # 1. verify_assertions 직접 검증: 유효 1건만 통과, 철회·비활성·후보·출처권한밖·지난판·종료·없는ID 차단
        checked = await bundle.store.verify_assertions(
            _flt("anon"),
            [aids["pub_hist_ok"], aids["revoked"], aids["inactive"], aids["candidate"],
             aids["all_hr"], aids["stale_ev"], aids["expired_src"], uuid.uuid4()],
        )
        assert list(checked) == [aids["pub_hist_ok"]]
        assert checked[aids["pub_hist_ok"]].object_key == "SP-HISTORY"

        # 2. 엔진 경로: 위조된 object_key · cond 를 PG 권위 필드로 대체하고 무효 간선은 모두 제거
        eng = KnowledgeEngine(bundle.keyword, bundle.vector, bundle.laws, ForgingGraph(),
                              bundle.store, FakeEmbedder(), _cfg(), waits=False)
        pub_items = await eng.procedure_graph(GraphQuery(["SP-PUB"], gate=Gate.READ, hops=5), default_reader(ACTORS["anon"]), today=TODAY)
        assert [s["doc_id"] for s in pub_items[0].meta["next_steps"]] == ["SP-HISTORY"]

        conf_items = await eng.procedure_graph(GraphQuery(["C15-A"], gate=Gate.READ, hops=5), default_reader(ACTORS["anon"]), today=TODAY)
        assert [(c["target_doc_id"], c["priority_rule"]) for c in conf_items[0].meta["conflicts"]] == [
            ("C15-CONF1", "세칙 우선")
        ]

    run_ports(go)


# 15. 계약 3: 관계별 탐색 분리(PRECEDES 다중 홉 · REQUIRES_FORM 1-hop out 전용 · CONFLICTS_WITH 1-hop 직접 조회)
def test_contract_15_relation_separation_precedes_forms_conflicts(run_ports):
    async def go(bundle, _pool):
        items = await bundle.engine.procedure_graph(GraphQuery(["C15-A"], gate=Gate.READ, hops=5), default_reader(ACTORS["anon"]), today=TODAY)
        assert len(items) == 1
        meta = items[0].meta
        # PRECEDES 만 다중 홉(C15-B → C15-C), 서식(C15-F1)과 서식 뒤 단계(C15-AFTER-FORM)는 절차에 섞이지 않음
        assert [(s["doc_id"], s.get("required_form_id")) for s in meta["next_steps"]] == [
            ("C15-B", "C15-F1"),
            ("C15-C", None),
        ]
        # CONFLICTS_WITH 는 씨앗 1-hop 직접 조회만(C15-CONF1 → C15-CONF2 연쇄 차단)
        assert [c["target_doc_id"] for c in meta["conflicts"]] == ["C15-CONF1"]

    run_ports(go)


# 16. 계약 3: GraphBudget 상한(max_hops·max_visited·max_edges·frontier_limit)·순환 안전·다중 씨앗 배치 공정 예산
def test_contract_16_graph_budget_cycles_and_batch_fairness(run_ports):
    async def go(bundle, pool):
        # 1. 순환 안전: C16-CYC1 <-> C16-CYC2 무한 루프 없이 1단계씩 종료
        cyc = await bundle.engine.procedure_graph(GraphQuery(["C16-CYC1"], gate=Gate.READ, hops=5), default_reader(ACTORS["anon"]), today=TODAY)
        assert [s["doc_id"] for s in cyc[0].meta["next_steps"]] == ["C16-CYC2"]
        assert [s["doc_id"] for s in cyc[0].meta["prev_steps"]] == ["C16-CYC2"]

        # 2. max_hops=1: C16-H0 → C16-H1 까지만(C16-H2 차단)
        hop1 = await bundle.engine.procedure_graph(GraphQuery(["C16-H0"], gate=Gate.READ, hops=1), default_reader(ACTORS["anon"]), today=TODAY)
        assert [s["doc_id"] for s in hop1[0].meta["next_steps"]] == ["C16-H1"]

        # 3. max_visited_vertices=2: 단일 씨앗 C16-S1 은 이웃 1건만 허용(seen={C16-S1, C16-S1-N1})
        vis_eng = build_pg_search(pool, FakeEmbedder(), _cfg(graph_max_visited=2), waits=False).engine
        vis = await vis_eng.procedure_graph(GraphQuery(["C16-S1"], gate=Gate.READ, hops=5), default_reader(ACTORS["anon"]), today=TODAY)
        assert len(vis[0].meta["next_steps"]) == 1

        # 4. 다중 씨앗 배치 공정 예산 + P3-1 conflictsWith 우선 확보:
        #    S1 이 precedes 팬아웃 6개여도 max_edges=4 에서 S1 충돌 경고(C16-S1-CONF)가 유실되지 않고 뒤 씨앗 S2 1-hop 도 유지
        fair_eng = build_pg_search(pool, FakeEmbedder(), _cfg(graph_max_edges=4, graph_frontier_limit=2), waits=False).engine
        fair = await fair_eng.procedure_graph(GraphQuery(["C16-S1", "C16-S2"], gate=Gate.READ, hops=5), default_reader(ACTORS["anon"]), today=TODAY)
        by_src = {item.source_doc_id: [s["doc_id"] for s in item.meta["next_steps"]] for item in fair}
        by_conf = {item.source_doc_id: [c["target_doc_id"] for c in item.meta["conflicts"]] for item in fair}
        assert by_conf.get("C16-S1") == ["C16-S1-CONF"]
        assert "C16-S2-N1" in by_src.get("C16-S2", [])
        assert len(by_src.get("C16-S1", [])) >= 1

        # 5. P2-2 다중 씨앗 1-hop visited_cap 엄수: 2씨앗 × max_visited_vertices=2 → 방문 상한 4(씨앗 2 + 이웃 2)
        multi_vis_eng = build_pg_search(pool, FakeEmbedder(), _cfg(graph_max_visited=2, graph_max_edges=50), waits=False).engine
        multi_vis = await multi_vis_eng.procedure_graph(GraphQuery(["C16-S1", "C16-S2"], gate=Gate.READ, hops=5), default_reader(ACTORS["anon"]), today=TODAY)
        mv_by_src = {item.source_doc_id: [s["doc_id"] for s in item.meta["next_steps"]] for item in multi_vis}
        assert len(mv_by_src.get("C16-S1", [])) == 1
        assert mv_by_src.get("C16-S2", []) == ["C16-S2-N1"]

    run_ports(go)


# 17. P0-1/P1-1 경로 단위 ACL: 단일·다중 씨앗 및 양방향 비권한/폐기 경유 차단
def test_contract_17_path_acl_blocks_hidden_hops_and_retired_expansion(run_ports, ports_env):
    v = ports_env["versions"]

    async def go(bundle, pool):
        # anon 은 비권한 C17-HR 경유 차단(C17-TARGET 미도달) + 폐기 리프 C17-RETIRED 는 표시하되 C17-AFTER-RET 비확장
        on_eng = build_pg_search(pool, FakeEmbedder(), _cfg(), waits=False).engine
        on_items = await on_eng.procedure_graph(GraphQuery(["C17-PUB"], gate=Gate.READ, hops=5), default_reader(ACTORS["anon"]), today=TODAY)
        on_next = [(s["doc_id"], s["is_active"]) for s in on_items[0].meta["next_steps"]]
        assert on_next == [("C17-RETIRED", False)]

        # P1-1 다중 씨앗 회귀: [C17-PUB, C17-TARGET, C17-AFTER-RET] 동시 조회 시 out/in 1-hop 간선이
        # build_graph_meta 에서 비권한(C17-HR) · 폐기(C17-RETIRED) 중간 정점을 가로질러 재연결되지 않음
        multi_items = await on_eng.procedure_graph(
            GraphQuery(["C17-PUB", "C17-TARGET", "C17-AFTER-RET"], gate=Gate.READ, hops=5), default_reader(ACTORS["anon"]), today=TODAY
        )
        multi_by_src = {item.source_doc_id: item.meta for item in multi_items}
        assert [(s["doc_id"], s["is_active"]) for s in multi_by_src["C17-PUB"]["next_steps"]] == [
            ("C17-RETIRED", False)
        ]
        assert "C17-TARGET" not in multi_by_src  # 앞 단계가 숨은 문서뿐이면 흐름도가 없음
        assert [(s["doc_id"], s["is_active"]) for s in multi_by_src["C17-AFTER-RET"]["prev_steps"]] == [
            ("C17-RETIRED", False)
        ]

        # P1-1 단일 씨앗 양방향 회귀: A -> X(비권한), B(가시) -> A, X -> B 구조에서
        # in 2-hop 으로 수집된 X -> B 간선이 A.next_steps(A -> X -> B) 로 재연결되지 않음
        bi_items = await on_eng.procedure_graph(GraphQuery(["C17-BI-A"], gate=Gate.READ, hops=5), default_reader(ACTORS["anon"]), today=TODAY)
        assert len(bi_items) == 1
        assert bi_items[0].meta["next_steps"] == []
        assert [(s["doc_id"], s["is_active"]) for s in bi_items[0].meta["prev_steps"]] == [("C17-BI-B", True)]

        # 권한 있는 HR 직원은 C17-BI-HR 을 합법 경유해 C17-BI-B 까지 양방향 도달
        bi_hr_items = await on_eng.procedure_graph(GraphQuery(["C17-BI-A"], gate=Gate.READ, hops=5), default_reader(ACTORS["hr"]), today=TODAY)
        assert [(s["doc_id"], s["is_active"]) for s in bi_hr_items[0].meta["next_steps"]] == [
            ("C17-BI-HR", True), ("C17-BI-B", True)
        ]

        # graph_hybrid 검색에서도 C17-TARGET · C17-AFTER-RET 가 그래프 채널로 유입되지 않음(임시 청크 삽입 후 정리)
        temp_ids = []
        async with pool.acquire() as conn:
            try:
                for doc_id, title, body in (
                    ("C17-PUB", "경로공개 시작", "경로표지공개 시작문서"),
                    ("C17-TARGET", "경로도착 공개", "경로도착 공개문서"),
                    ("C17-AFTER-RET", "경로폐기 뒤문서", "경로폐기 뒤문서"),
                ):
                    temp_ids.append(await _insert_chunk(conn, doc_id, "v1.0", v[doc_id]["v1.0"], 1, title, "제1조", body))
                on_res = await on_eng.retrieve(RetrievalQuery("경로표지공개", strategy="graph_hybrid", gate=Gate.READ, tuning=tuned(graph__seed_documents=1)), default_reader(ACTORS["anon"]), today=TODAY)
                graph_docs = [c.doc.doc_id for c in on_res.chunks if c.graph_rank is not None]
                assert "C17-PUB" in graph_docs
                assert "C17-TARGET" not in graph_docs and "C17-AFTER-RET" not in graph_docs
            finally:
                if temp_ids:
                    await conn.execute("DELETE FROM chunk WHERE chunk_id = ANY($1::text[])", temp_ids)

        # 권한 있는 HR 직원은 C17-HR 을 합법 경유해 C17-TARGET 도달(폐기 C17-RETIRED 이후 C17-AFTER-RET 는 여전히 차단)
        hr_items = await on_eng.procedure_graph(GraphQuery(["C17-PUB"], gate=Gate.READ, hops=5), default_reader(ACTORS["hr"]), today=TODAY)
        hr_next = [(s["doc_id"], s["is_active"]) for s in hr_items[0].meta["next_steps"]]
        assert ("C17-HR", True) in hr_next and ("C17-TARGET", True) in hr_next
        assert ("C17-RETIRED", False) in hr_next and all(d != "C17-AFTER-RET" for d, _ in hr_next)

    run_ports(go)


# 18. P0-4 검색 장애 vs R3 6상태 분리: 단일 채널 폴백(graph_hybrid 키워드 장애 강등) vs 전 채널 장애 REST/MCP 503
def test_contract_18_search_failure_vs_r3_six_states_and_503(run_ports, caplog):
    class FailingKeyword:
        async def search(self, flt, query, k):
            raise IndexUnavailable("bm25 down")

        async def representative(self, flt, doc_ids, query):
            raise IndexUnavailable("bm25 rep down")

        async def term_stats(self, today):
            raise IndexUnavailable("stats down")

    class FailingVector:
        async def search(self, flt, vec, k):
            raise IndexUnavailable("vector down")

    async def go(bundle, pool):
        # 1. 벡터 장애 → 키워드 폴백(is_fallback=True, EMBEDDING_UNAVAILABLE)
        vec_down = KnowledgeEngine(bundle.keyword, FailingVector(), bundle.laws, bundle.graph,
                                   bundle.store, FakeEmbedder(), _cfg(), waits=False)
        r_vec = await vec_down.retrieve(RetrievalQuery("계약검증", gate=Gate.READ, tuning=TUNING), default_reader(ACTORS["hr"]), today=TODAY)
        assert r_vec.chunks and r_vec.status == Status(True, ("EMBEDDING_UNAVAILABLE",))
        assert r_vec.vector_top1_cosine is None

        # 2. 키워드 장애 → 벡터 폴백(is_fallback=True, OpenAPI 동결로 reason_codes=(), search.keyword_fallback 로그)
        #    + graph_hybrid 에서 representative 연쇄 503 없이 graph_rows=[] 로 안전 강등
        kw_down = KnowledgeEngine(FailingKeyword(), bundle.vector, bundle.laws, bundle.graph,
                                  bundle.store, FakeEmbedder(), _cfg(), waits=False)
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="rag_api.knowledge_engine.engine"):
            r_kw = await kw_down.retrieve(RetrievalQuery("계약검증", strategy="graph_hybrid", gate=Gate.READ, tuning=TUNING), default_reader(ACTORS["hr"]), today=TODAY)
        assert r_kw.chunks and r_kw.status == Status(True, ())
        assert r_kw.trace.keyword_hits == 0 and r_kw.trace.graph_hits == 0 and r_kw.trace.vector_hits > 0
        assert any(getattr(r, "event", None) == "search.keyword_fallback" for r in caplog.records)

        # 3. 전 채널 장애 → InsufficientEvidence 가 아니라 IndexUnavailable → REST/MCP 공통 어댑터 503 SERVICE_UNAVAILABLE
        both_down = KnowledgeEngine(FailingKeyword(), FailingVector(), bundle.laws, bundle.graph,
                                    bundle.store, FakeEmbedder(), _cfg(), waits=False)
        with pytest.raises(IndexUnavailable):
            await both_down.retrieve(RetrievalQuery("계약검증", gate=Gate.READ, tuning=TUNING), default_reader(ACTORS["hr"]), today=TODAY)

        from rag_api.knowledge_engine import term_stats

        await term_stats.refresh(bundle.keyword, today=TODAY)
        req = SimpleNamespace(
            app=SimpleNamespace(
                state=SimpleNamespace(
                    engine=both_down,
                    llm=None,
                    rules=rules_mod.load(),
                    pool=pool,
                    rate_limiter=None,
                    settings_snapshot=settings_snapshot(
                        departments={"HR": "인사", "FIN": "재무", "COMMON": "공통"},
                        qa_departments=QADepartments({}, {}),
                    ),
                )
            ),
            client=SimpleNamespace(host="127.0.0.1"),
            headers={},
            state=SimpleNamespace(),
        )
        with pytest.raises(ApiError) as search_err:
            await run_search(req, ACTORS["hr"], SearchRequest(query="계약검증"), "tr-search-503")
        assert (search_err.value.http_status, search_err.value.code) == (503, "SERVICE_UNAVAILABLE")

        with pytest.raises(ApiError) as qa_err:
            await run_qa(req, ACTORS["hr"], QARequest(question="계약검증"), "tr-qa-503")
        assert (qa_err.value.http_status, qa_err.value.code) == (503, "SERVICE_UNAVAILABLE")

        # 실제 FastAPI REST 엔드포인트에서도 HTTP 503 JSON 반환 확인
        from rag_api.auth.context import get_auth_context
        from rag_api.main import create_app

        app = create_app()
        app.state.engine = both_down
        app.state.llm = None
        app.state.rules = rules_mod.load()
        app.state.pool = pool
        app.state.rate_limiter = None
        app.state.settings_snapshot = req.app.state.settings_snapshot
        app.dependency_overrides[get_auth_context] = lambda: ACTORS["hr"]
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            rs = await client.post("/api/v1/search/documents", json={"query": "계약검증"})
            rq = await client.post("/api/v1/qa/answers", json={"question": "계약검증"})
        assert rs.status_code == 503 and rs.json()["error"]["code"] == "SERVICE_UNAVAILABLE"
        assert rq.status_code == 503 and rq.json()["error"]["code"] == "SERVICE_UNAVAILABLE"

    run_ports(go)


# 19. Phase 2A 도입부: FallbackGraphStore SAVEPOINT/독립 트랜잭션 격리(InFailedSqlTransactionError 0), DB_UNAVAILABLE 503 전파,
#     verify_age_ready fail-closed, PgGraphSync unnest RETURNING + AgeGraphSync 실패 단일 트랜잭션 롤백
def test_contract_19_fallback_graph_store_savepoint_and_age_entry_invariants(run_ports, ports_env, caplog):
    aids = ports_env["assertion_ids"]

    async def go(bundle, pool):
        flt = _flt("anon")
        # 1. 실제 v2.4 PG17(AGE 미설치)에서 verify_age_ready 는 fail-closed RuntimeError
        async with pool.acquire() as conn:
            with pytest.raises(RuntimeError, match="age"):
                await verify_age_ready(conn, "rag_graph")

        # 2. build_search(graph_backend="age") → 실제 PG17 에서 AgeGraphStore 가 SQL 오류를 내도
        #    FallbackGraphStore 가 PgGraphStore 로 안전 폴백해 동일 결과 반환
        age_bundle = build_search(pool, FakeEmbedder(), _cfg(graph_backend="age"), waits=False)
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="rag_api.knowledge_engine.age_backend"):
            edges_via_pool = await age_bundle.graph.step_edges(
                flt, ["SP-PUB"], relation_type="precedes", direction="out", limit=10
            )
        assert {e.assertion_id for e in edges_via_pool} == {aids["pub_all"], aids["pub_hist_ok"]}
        assert any(getattr(r, "event", None) == "search.graph_fallback" for r in caplog.records)

        # 3. 공유 커넥션이 이미 바깥 트랜잭션 안에 있을 때도 SAVEPOINT 롤백으로 InFailedSqlTransactionError 0건
        async with pool.acquire() as shared_conn:
            class SharedConnPool:
                @asynccontextmanager
                async def acquire(self):
                    yield shared_conn

            shared_pool = SharedConnPool()
            shared_fallback = FallbackGraphStore(
                AgeGraphStore(shared_pool, "rag_graph", timeout_ms=2000),
                build_pg_search(shared_pool, FakeEmbedder(), _cfg(), waits=False).graph,
            )
            async with shared_conn.transaction():
                edges_in_tx = await shared_fallback.step_edges(
                    flt, ["SP-PUB"], relation_type="precedes", direction="out", limit=10
                )
                assert {e.assertion_id for e in edges_in_tx} == {aids["pub_all"], aids["pub_hist_ok"]}
                assert await shared_conn.fetchval("SELECT 1") == 1  # 바깥 트랜잭션 정상 유지

        # 4. DB_UNAVAILABLE 은 폴백하지 않고 즉시 재발생(503 경로)
        class ConnDropPrimary:
            async def step_edges(self, *args, **kwargs):
                raise asyncpg.PostgresConnectionError("pg down")

        called = []

        class SpyFallback:
            async def step_edges(self, *args, **kwargs):
                called.append(True)
                return []

        with pytest.raises(asyncpg.PostgresConnectionError):
            await FallbackGraphStore(ConnDropPrimary(), SpyFallback()).step_edges(
                flt, ["SP-PUB"], relation_type="precedes", direction="out", limit=10
            )
        assert called == []

        # 5. 실 PG17 에서 PgGraphSync unnest RETURNING assertion_id 확인 + AgeGraphSync 실패 시 단일 트랜잭션 롤백 일관성
        from rag_pipeline.age_sync import AgeGraphSync
        from rag_pipeline.graph_sync import PgGraphSync

        head = {"doc_id": "SP-PUB", "step_next": ["SP-TIE-A"], "required_form_id": "SP-TIE-B"}
        doc_row = {"security_level": "D", "allowed_depts": ["PUBLIC"]}
        vid = ports_env["versions"]["SP-PUB"]["v1.0"]

        async with pool.acquire() as conn:
            before_count = await conn.fetchval(
                "SELECT count(*) FROM knowledge_assertion WHERE source_doc_id = 'SP-PUB'"
            )
            # 5-a. PgGraphSync unnest RETURNING assertion_id (세이브포인트 롤백으로 DB 무변경)
            try:
                async with conn.transaction():
                    synced = await PgGraphSync().sync_rule_edges(conn, head, vid, doc_row)
                    assert len(synced) == 2
                    assert all(isinstance(e.assertion_id, uuid.UUID) for e in synced)
                    assert {(e.relation_type, e.subject_key, e.object_key) for e in synced} == {
                        ("precedes", "SP-PUB", "SP-TIE-A"),
                        ("requiresForm", "SP-PUB", "SP-TIE-B"),
                    }
                    found = await conn.fetchval(
                        "SELECT count(*) FROM knowledge_assertion WHERE assertion_id = ANY($1::uuid[])",
                        [e.assertion_id for e in synced],
                    )
                    assert found == 2
                    raise RuntimeError("rollback_probe")
            except RuntimeError as exc:
                assert str(exc) == "rollback_probe"

            # 5-b. AgeGraphSync 가 AGE 미설치 PG17 에서 실패하면 같은 트랜잭션의 PgGraphSync INSERT 도 함께 롤백됨
            with pytest.raises(asyncpg.PostgresError):
                async with conn.transaction():
                    await AgeGraphSync(PgGraphSync(), "rag_graph").sync_rule_edges(conn, head, vid, doc_row)

            after_count = await conn.fetchval(
                "SELECT count(*) FROM knowledge_assertion WHERE source_doc_id = 'SP-PUB'"
            )
            assert after_count == before_count

    run_ports(go)


# ---- 사내 키워드 문장의 계획

FILLER = """
WITH made AS (
    INSERT INTO document (doc_id, title, doc_type, source_tier, knowledge_pack, dept_owner, allowed_depts, security_level)
    SELECT 'KW-' || n, '색인순서 문서 ' || n, 'standard_template', 1, 'it_service', 'COMMON', '{ALL_EMP}', 'C' FROM generate_series(1, 1500) n
), versions AS (
    INSERT INTO document_version (doc_id, doc_version, raw_markdown, content_hash, version_status, effective_from)
    SELECT 'KW-' || n, 'v1.0', '-', md5(n::text) || md5(n::text), 'active', '2025-01-01' FROM generate_series(1, 1500) n RETURNING doc_id, version_id
)
INSERT INTO chunk (chunk_id, doc_id, version_id, chunk_index, section_path, content, tsv, embedding)
SELECT doc_id || '::c' || i, doc_id, version_id, i, '제1조', '본문',
       to_tsvector('simple', repeat('색인순서 ', 1 + (i + length(doc_id)) % 4) || repeat('채움' || i || ' ', 40)), $1::halfvec
FROM versions, generate_series(1, 4) i
"""


def _reads_in_bm25_order(plan: dict) -> bool:
    """맞는 청크를 모두 꺼내 줄 세우지 않고 색인이 주는 순서대로 읽는 계획."""
    if plan["Node Type"] == "Sort":
        return False
    return plan.get("Index Name") == "idx_chunk_bm25" or any(map(_reads_in_bm25_order, plan.get("Plans", ())))


@asynccontextmanager
async def _undone(conn):
    """안에서 넣은 줄을 되돌림."""
    undo = conn.transaction()
    await undo.start()
    try:
        yield
    finally:
        await undo.rollback()


def test_keyword_sql_reads_the_index_in_order_and_answers_the_same(run_ports, ports_env):
    """플래너가 볼 수 있는 문서를 1건으로 어림하면 맞는 청크 수천 개의 점수를 모두 매김. 답은 모두 매겨 고른 것과 같아야 함."""
    async def check(_bundle, pool):
        async with pool.acquire() as conn, _undone(conn):
            await conn.execute("SET LOCAL enable_seqscan = on; SET LOCAL enable_sort = on; SET LOCAL plan_cache_mode = force_custom_plan")
            await conn.execute(FILLER, str(fake_vec("채움")))
            await conn.execute("UPDATE document d SET current_version_id = v.version_id FROM document_version v WHERE v.doc_id = d.doc_id AND d.doc_id LIKE 'KW-%'")
            await conn.execute("ANALYZE document, document_version, chunk")
            flt = access_filter(default_reader(ACTORS["fin"]), active_packs(ACTORS["fin"], False), TODAY, gate=Gate.READ)
            sql, args = render(KEYWORD_SQL, where=predicate(flt), q="색인순서", k=20)
            every, all_args = render(KEYWORD_SQL, where=predicate(flt), q="색인순서", k=10000)
            assert _reads_in_bm25_order(json.loads(await conn.fetchval("EXPLAIN (FORMAT JSON) " + sql, *args))[0]["Plan"])
            ordered = [round(r["bm25"], 6) for r in await conn.fetch(sql, *args)]
            await conn.execute("SET LOCAL enable_indexscan = off")  # 모두 꺼내 점수를 매기는 쪽
            assert not _reads_in_bm25_order(json.loads(await conn.fetchval("EXPLAIN (FORMAT JSON) " + every, *all_args))[0]["Plan"])
            everything = await conn.fetch(every, *all_args)
            assert len(everything) == 6000 and ordered == [round(r["bm25"], 6) for r in everything][:20]
    run_ports(check)


def test_keyword_search_is_planned_with_its_own_values_on_every_call(run_ports, ports_env):
    """여섯 번째부터 값을 모르는 계획으로 바뀌면 오래 쓴 연결에서만 느려짐."""
    async def check(_bundle, _pool):
        async with asyncpg.create_pool(ports_env["dsn"], min_size=1, max_size=1) as pool:
            for _ in range(10):
                assert await PgKeywordIndex(pool).search(_flt("fin"), " ".join(tokenize_ko("계약검증")), 20)
            plans = await pool.fetch("SELECT generic_plans, custom_plans FROM pg_prepared_statements WHERE statement LIKE $1", "%FROM chunk c JOIN%")
            assert [tuple(p) for p in plans] == [(0, 10)]
    run_ports(check)


def test_pointer_to_another_documents_version_never_shows_its_text(run_ports, ports_env):
    """현행 포인터가 남의 판을 가리키는 틀어진 줄(DB 제약이 막지 않음): 후보에 들어도 본문을 채울 때 걸러짐."""
    async def check(_bundle, pool):
        async with pool.acquire() as conn, _undone(conn):
            await conn.execute("UPDATE document SET current_version_id = $1 WHERE doc_id = 'SP-ALL'", ports_env["versions"]["SP-HR-B"]["v1.0"])
            sql, args = render(KEYWORD_SQL, where=predicate(_flt("fin")), q=" ".join(tokenize_ko("계약검증")), k=100)
            found = [r["chunk_id"] for r in await conn.fetch(sql, *args)]
            assert "SP-HR-B::v1.0::c001" in found
            assert "SP-HR-B::v1.0::c001" not in await DocumentStore(conn).hydrate_chunks(_flt("fin"), found)
    run_ports(check)


def test_waiting_out_the_minimum_time_holds_no_connection(ports_env):
    """연결이 하나뿐이어도 기다리는 찾기 여덟과 다른 질의가 서로 막지 않음."""
    async def go():
        async with asyncpg.create_pool(ports_env["dsn"], min_size=1, max_size=1) as pool:
            eng = build_pg_search(pool, FakeEmbedder(), _cfg(), waits=True).engine
            waiting = [asyncio.ensure_future(eng.retrieve(RetrievalQuery("계약검증", gate=Gate.READ, tuning=tuned(min_ms=60_000)), default_reader(ACTORS["fin"]), today=TODAY)) for _ in range(8)]
            await asyncio.sleep(1)  # 찾기는 끝나고 기다리는 중
            assert not any(t.done() for t in waiting) and await pool.fetchval("SELECT 1", timeout=5) == 1
            for t in waiting:
                t.cancel()
            await asyncio.gather(*waiting, return_exceptions=True)
    asyncio.run(go())
