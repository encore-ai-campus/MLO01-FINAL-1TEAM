"""The archive route searches version bodies under the present and historical ACLs."""
import asyncio
import json
import os
import re
from datetime import UTC, date, datetime
from html import unescape
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import UUID

import asyncpg
import pytest
from fastapi import Request

from fakes import TUNING
from readers import default_reader
from rag_api import main
from rag_api.contracts.search import ArchiveSearchRequest
from rag_api.audit.later import drain
from rag_api.knowledge_engine.ports import ArchiveQuery
from rag_api.search import archive
from rag_shared import rate_limits
from rag_shared.auth_context import AuthContext, get_auth_context
from rag_shared.current_version import today_kst
from rag_shared.sql import render
from rag_shared.tokenize import tokenize_ko, tsv_source
from rag_shared.version_header import split_header
from integration_accounts import LOGIN
from requester import headers, install

PATH = "/api/v1/search/archive"
TERM = "자료추적기록"
FUZZY = "정밀비용배분"
LATIN = "allocationprocess"
BOUNDARY_CASES = (
    ("AX-BOUNDARY-LATIN", "abcdefg", "xbcdefgh", "abcde"),
    ("AX-BOUNDARY-KOREAN", "가나다라마바사", "아나다라마바사홍", "가나다라마"),
)
# 청크가 지워진 긴 지난 판: 찾는 말이 가운데 · 끝 · 맨 앞 · 서로 멀리(~ 는 긴 글)
LONG_TEXTS = {"AX-LEN-MID": "~긴글표식 정산기한 안내. ~", "AX-LEN-END": "~긴글표식 정산기한", "AX-LEN-TOP": "긴글표식 정산기한 ~", "AX-LEN-FAR": "긴글표식 ~정산기한 ~"}
FIN = headers(LOGIN["fin"])
HR = headers(LOGIN["hr"])
ADMIN = headers(LOGIN["admin"])
VECTOR = str([1.0] + [0.0] * 1023)


def front(body, depts="ALL_EMP", level="C", extra=""):
    return f"---\nallowed_depts: [{depts}]\nsecurity_level: {level}\n{extra}---\n{body}"


async def add_chunks(conn, key, tag, vid, raw, title, chunks=None, *, table="chunk"):
    """운영처럼 그 판 머리말의 title(없으면 문서 제목)로 청크 tsv 를 만듦(tsv_source). 청크를 주지 않으면 머리말 뒤 본문 하나."""
    meta, body = split_header(raw)
    if isinstance(meta.get("title"), str) and meta["title"]:
        title = meta["title"]
    for i, (section, content) in enumerate(chunks or [("본문", body)], 1):
        await conn.execute(
            f"INSERT INTO {table} (chunk_id,doc_id,version_id,chunk_index,section_path,content,tsv,embedding)"
            " VALUES ($1,$2,$3,$4,$5,$6,to_tsvector('simple',$7),$8::halfvec)",
            f"{key}::{tag}::c{i:03d}", key, vid, i, section, content, tsv_source(title, section, content), VECTOR,
        )


async def add_document(conn, key, *, published="현행 별도 규정 문장", archived=None, level="C", depts="ALL_EMP",
                       pack="base", current=True, until=None, title=None, old_status="archived", chunks=None,
                       archived_chunks=False):
    await conn.execute(
        "INSERT INTO document (doc_id,title,doc_type,source_tier,knowledge_pack,dept_owner,allowed_depts,security_level)"
        " VALUES ($1,$2,'official_policy',1,$3,'HR',ARRAY[$4]::varchar[],$5)",
        key, title or key, pack, depts, level,
    )
    if current:
        vid = await conn.fetchval(
            "INSERT INTO document_version (doc_id,doc_version,raw_markdown,content_hash,effective_from,effective_to)"
            " VALUES ($1,'v2.0',$2,$3,'2024-01-01',$4) RETURNING version_id", key, published, "0" * 64, until,
        )
        await conn.execute("UPDATE document SET current_version_id=$1 WHERE doc_id=$2", vid, key)
        await add_chunks(conn, key, "v2.0", vid, published, title or key, chunks)  # 현행 판에는 청크가 있음(불변식 4)
    if archived is not None:
        old = await conn.fetchval(
            "INSERT INTO document_version (doc_id,doc_version,raw_markdown,content_hash,version_status,effective_from,effective_to)"
            " VALUES ($1,'v1.0',$2,$3,$4,'2023-01-01','2023-12-31') RETURNING version_id", key, archived, "1" * 64, old_status,
        )
        if archived_chunks:  # 03:00 정리 전의 지난 판(chunk_history)
            await add_chunks(conn, key, "v1.0", old, archived, title or key, table="chunk_history")


@pytest.fixture(scope="module")
def archive_docs(test_dsn):
    async def seed():
        conn = await asyncpg.connect(test_dsn)
        try:
            await add_document(conn, "AX-CURRENT", published=f"규정 {TERM}")  # source_origin defaults to pipeline, knowledge_pack=base
            await add_document(conn, "AX-ARCHIVED", archived=front(f"확정 <mark>원본표식</mark> 기준은 {TERM} & 부록입니다."))
            await add_document(conn, "AX-OUTSIDE", archived=front(TERM), pack="ecommerce")
            await add_document(conn, "AX-BENCH", archived=front(TERM), pack="benchmark")
            await add_document(conn, "AX-WORK", archived=front(TERM), pack="it_service")
            await add_document(conn, "AX-EXPIRED", archived=front(TERM), until=date(2025, 1, 1))
            await add_document(conn, "AX-NO-POINTER", archived=front(TERM), current=False)
            await add_document(conn, "AX-ADMIN-A", archived=front(TERM, "HR", "B"), depts="HR", level="A")
            await add_document(conn, "AX-HEADER-A", published=front(TERM, level="A"), archived=front(TERM, "HR", "A"))
            await add_document(conn, "AX-HIDDEN-DOC", archived=front(f"{TERM} " * 5, "PUBLIC", "D"), depts="HR", level="B")
            await add_document(conn, "AX-HIDDEN-VERSION", archived=front(f"{TERM} {TERM}", "HR", "B"))
            await add_document(conn, "AX-PENDING", archived=front(TERM), old_status="pending_review")
            await add_document(conn, "AX-REJECTED", archived=front(TERM), old_status="rejected")
            await add_document(conn, "AX-HEADER-ONLY", archived=front("다른 본문", extra=f"title: {TERM}\n"))
            await add_document(conn, "AX-TITLE-ONLY", title=TERM)
            await add_document(conn, "AX-UNCLOSED", published=f"---\nallowed_depts: [ALL_EMP]\n{TERM}")
            await add_document(conn, "AX-LONG", archived=front(TERM, extra="note: " + "x" * 4100 + "\n"))
            await add_document(conn, "AX-MALFORMED", archived=f"---\nallowed_depts: [invalid\n---\n{TERM}")
            await add_document(conn, "AX-HEADERLESS-OLD", archived=TERM)
            await add_document(conn, "AX-FALLBACK", archived=f"---\nallowed_depts: [ALL_EMP]\n---\n{TERM}")
            await add_document(conn, "AX-TIE-B", archived=front("동일조건기록"))
            await add_document(conn, "AX-TIE-A", published="동일조건기록", archived=front("동일조건기록"))
            await add_document(conn, "AX-FUZZY", archived=front(
                "머리말 뒤 첫 장 무관한 글. " * 100 + f" <script> <p> {FUZZY}을 {LATIN}ing 처리합니다. & 기한까지 제출",
                extra="note: " + "원천 기록 참고 자료 메모 " * 180 + "\n",
            ))
            sentence = "직원은 업무상 출장을 다녀온 뒤 정해진 기한 안에 <script>증빙</script>을 붙여 비용을 신청하고 부서장의 승인을 받아야 한다. "
            for key, text in LONG_TEXTS.items():
                await add_document(conn, key, archived=front(text.replace("~", sentence * 40)))
            for doc_id, _, early, late in BOUNDARY_CASES:
                await add_document(conn, doc_id, archived=front(f"{early} {late}"))
            # 청크 경로: 청크가 있는 지난 판의 열람 · 판 상태
            green = "녹차단서 안내 <b>굵게</b> & 끝"
            await add_document(conn, "AX-CN-OPEN", archived=front(green), archived_chunks=True)
            await add_document(conn, "AX-CN-NARROW", archived=front(green, "HR", "B"), archived_chunks=True)
            await add_document(conn, "AX-CN-HEAD-A", archived=front(green, "HR", "A"), archived_chunks=True)
            await add_document(conn, "AX-CN-PENDING", archived=front(green), archived_chunks=True, old_status="pending_review")
            await add_document(conn, "AX-CN-REJECTED", archived=front(green), archived_chunks=True, old_status="rejected")
            await add_document(conn, "AX-CN-OUTSIDE", archived=front(green), archived_chunks=True, pack="ecommerce")
            await add_document(conn, "AX-CN-DOC-A", archived=front(green, "HR", "B"), archived_chunks=True, depts="HR", level="A")
            await add_document(conn, "AX-CN-EXPIRED", archived=front(green), archived_chunks=True, until=date(2025, 1, 1))
            await add_document(conn, "AX-CN-NO-POINTER", archived=front(green), archived_chunks=True, current=False)
            # 청크 경로: 일치 규칙
            await add_document(conn, "AX-CN-SPLIT", published="백두산 등반\n한라산 등반",
                               chunks=[("가절", "백두산 등반"), ("나절", "한라산 등반")])
            await add_document(conn, "AX-CN-HALF", published="백두산 등반")
            await add_document(conn, "AX-CN-JOSA", published="출장 경비 정산 절차")
            await add_document(conn, "AX-CN-TITLE", title="지리산 안내", published="다른 본문 문장")
            await add_document(conn, "AX-CN-HEADER-TITLE", published=front("다른 본문 문장", extra="title: 계룡산 규정\n"))
            await add_document(conn, "AX-CN-SECTION", title="산행 규정", published="## 속리산 절차\n신청서를 제출합니다",
                               chunks=[("속리산 절차", "신청서를 제출합니다")])
            await add_document(conn, "AX-CN-RENAMED", title="가야산 월출산 내장산 치악산",
                               archived=front("치악산 탐방", extra="title: 덕유산\n"), archived_chunks=True)
            await add_document(conn, "AX-CN-SPAN", title="신입 온보딩", published="## 체크리스트 안내\n서류 제출",
                               chunks=[("체크리스트 안내", "서류 제출")])
            await add_document(conn, "AX-CN-VERB", published="문을 닫았다")
            await add_document(conn, "AX-CN-WIDE", published="ＡＢＣＤＥ 표기")
            # 청크 경로: 순서 · limit
            await add_document(conn, "AX-CN-TOP-A", published=front("설악산 " * 5, level="A"))
            await add_document(conn, "AX-CN-NEXT", published="설악산 안내")
            await add_document(conn, "AX-CN-FILL-A", published="금강산 안내")
            await add_document(conn, "AX-CN-FILL-B", published="금강산 수확 금강산")
            await add_document(conn, "AX-CN-FILL-OLD", archived=front("금강산 " * 8))
        finally:
            await conn.close()

    async def cleanup():
        conn = await asyncpg.connect(test_dsn)
        try:
            await conn.execute("DELETE FROM auth_audit_log WHERE detail_json->>'doc_id' LIKE 'AX-%'")
            await conn.execute("DELETE FROM document WHERE doc_id LIKE 'AX-%'")
        finally:
            await conn.close()

    asyncio.run(seed())
    yield
    asyncio.run(cleanup())


async def find(client, query=TERM, actor=FIN, **params):
    response = await client.post(PATH, json={"query": query, **params}, headers=actor)
    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {"results", "term_cards", "status", "trace_id"}
    assert body["trace_id"].startswith("arch-")
    assert body["status"] == {"complete": True, "is_fallback": False, "reason_codes": []}
    for row in body["results"]:
        assert set(row) == {"doc_id", "title", "doc_type", "doc_version", "version_status", "is_current",
                            "effective_from", "effective_to", "snippet"}
    return body


def test_archive_date_edges_and_existing_document_view(api, archive_docs, monkeypatch):
    install(monkeypatch)

    async def run(client, conn):
        for start in ("2023-01-01", "2023-12-31"):
            body = await find(client, doc_id="AX-ARCHIVED", as_of_date=start)
            hit, = body["results"]
            assert (hit["doc_version"], hit["is_current"], hit["version_status"]) == ("v1.0", False, "archived")
            assert f"<mark>{TERM}</mark>" in hit["snippet"]
            assert "<mark>원본표식</mark>" not in hit["snippet"] and "&amp;" in hit["snippet"]
        assert not (await find(client, doc_id="AX-ARCHIVED", as_of_date="2024-01-01"))["results"]
        assert not (await find(client, doc_id="AX-ARCHIVED", as_of_date="2022-12-31"))["results"]
        assert (await find(client, doc_id="AX-ARCHIVED"))["results"] == [hit]
        assert not await conn.fetchval("SELECT EXISTS (SELECT FROM chunk JOIN document_version USING (version_id)"
                                       " WHERE chunk.doc_id='AX-ARCHIVED' AND doc_version='v1.0')")
        assert not await conn.fetchval("SELECT EXISTS (SELECT FROM chunk_history JOIN document_version USING (version_id)"
                                       " WHERE chunk_history.doc_id='AX-ARCHIVED' AND doc_version='v1.0')")
        assert not await conn.fetchval("SELECT EXISTS(SELECT FROM auth_audit_log WHERE detail_json->>'doc_id'='AX-ARCHIVED')")
        opened = await client.get(f"/api/v1/documents/{hit['doc_id']}", params={"doc_version":hit["doc_version"]}, headers=FIN)
        assert opened.status_code == 200 and opened.json()["doc_version"] == "v1.0", opened.text
        await drain()
        detail = await conn.fetchval("SELECT detail_json::text FROM auth_audit_log"
                                     " WHERE action='doc_view' AND detail_json->>'trace_id'=$1", opened.json()["trace_id"])
        assert json.loads(detail)["via"] == "archive"
        active, = (await find(client, doc_id="AX-CURRENT", as_of_date="2024-01-01"))["results"]
        assert (active["is_current"], active["version_status"], active["effective_to"]) == (True, "active", None)

    api(run)


def test_term_cards_are_the_ones_of_the_basic_search(api, monkeypatch):
    install(monkeypatch)

    async def run(client, conn):
        async def cards(login, query):
            found = await client.post("/api/v1/search/documents", json={"query": query}, headers=headers(login))
            body = await find(client, query=query, actor=headers(login), as_of_date="1999-01-01")
            assert body["term_cards"] == found.json()["term_cards"], (login, query)
            return [card["concept_id"] for card in body["term_cards"]], len(body["results"])
        assert await cards(LOGIN["fin"], "지결") == (["CON-FIN-001"], 0)  # 결과가 없어도 뜻은 나옴
        assert await cards(LOGIN["hr"], "연봉밴드") == (["CON-HR-002B"], 0)  # 인사팀 B급 용어
        assert (await cards(LOGIN["fin"], "연봉밴드"))[0] == []
        assert (await cards(LOGIN["fin"], "정산 기한"))[0] == []
    api(run)


def test_archive_applies_both_acl_filters_body_match_and_pack_before_limit(api, archive_docs, monkeypatch):
    install(monkeypatch)

    async def run(client, _):
        shared = {"AX-ARCHIVED", "AX-CURRENT", "AX-WORK", "AX-FALLBACK"}
        body = await find(client, query=f"  {TERM}  ", limit=4)
        assert {row["doc_id"] for row in body["results"]} == shared
        body = await find(client, actor=ADMIN, limit=50)
        assert {row["doc_id"] for row in body["results"]} == shared  # 기본값에서 COMMON ADMIN 도 HR 전용 B급은 못 봄(12-31 사용자)
        assert not (await find(client, actor=HR, doc_id="AX-ADMIN-A"))["results"]

    api(run)


def test_archive_ties_and_late_trigram_excerpt_share_the_database_operator(api, archive_docs, monkeypatch):
    install(monkeypatch)

    async def run(client, conn):
        rows = (await find(client, query="동일조건기록"))["results"]
        assert [(r["doc_id"], r["doc_version"]) for r in rows] == [
            ("AX-TIE-A", "v2.0"), ("AX-TIE-A", "v1.0"), ("AX-TIE-B", "v1.0")]
        # The generic test cluster can use LC_CTYPE=C, where pg_trgm has no Korean word characters.
        query = FUZZY if await conn.fetchval("SELECT cardinality(show_trgm($1))", FUZZY) else LATIN
        row, = (await find(client, query=query, doc_id="AX-FUZZY"))["results"]
        raw_match = await conn.fetchrow(
            "SELECT raw_markdown %> $1::text AS trgm, to_tsvector('simple', raw_markdown) @@ plainto_tsquery('simple', $1) AS fts"
            " FROM document_version WHERE doc_id='AX-FUZZY' AND version_status='archived'", query)
        assert (raw_match["trgm"], raw_match["fts"]) == (True, False)
        snippet = row["snippet"]
        matched = re.search(r"<mark>(.*?)</mark>", snippet)[1]
        assert await conn.fetchval("SELECT $1::text %> $2::text", unescape(matched), query)
        assert f"{FUZZY}을" in re.sub(r"</?mark>", "", snippet)
        assert "&lt;script&gt;" in snippet and "&lt;p&gt;" in snippet and "&amp;" in snippet
        assert "<script>" not in snippet and "<p>" not in snippet
        if output := os.environ.get("RAG_ARCHIVE_EXPLAIN_OUT"):
            await capture_plan(conn, query, Path(output))

    api(run)


def test_archive_trigram_excerpt_does_not_create_word_boundaries(api, archive_docs, monkeypatch):
    install(monkeypatch)

    async def run(client, conn):
        for doc_id, query, early, late in BOUNDARY_CASES:
            if not await conn.fetchval("SELECT cardinality(show_trgm($1))", query):
                continue  # The generic C locale has no Korean trigrams.
            checks = await conn.fetchrow(
                "SELECT $2::text %> $1::text, left($2, length($2) - 1) %> $1::text, $3::text %> $1::text", query, early, late,
            )
            assert tuple(checks) == (False, True, True)
            hit, = (await find(client, query=query, doc_id=doc_id))["results"]
            assert hit["snippet"] == f"{early} <mark>{late}</mark>"

    api(run)


def test_archive_chunk_path_applies_version_status_and_both_acl_filters(api, archive_docs, monkeypatch):
    install(monkeypatch)

    async def run(client, _):
        # 청크가 있는 지난 판: 허용 · 머리말로 좁혀진 판 · 머리말 A, 검수 대기 · 반려 판, 팩 밖 · 문서 A급 · 종료 · 포인터 없음
        for actor, docs in ((FIN, {"AX-CN-OPEN"}), (HR, {"AX-CN-OPEN", "AX-CN-NARROW"}), (ADMIN, {"AX-CN-OPEN"})):
            rows = (await find(client, query="녹차단서", actor=actor, limit=50))["results"]
            assert {(r["doc_id"], r["doc_version"], r["version_status"], r["is_current"]) for r in rows} == {
                (doc, "v1.0", "archived", False) for doc in docs}
        hit, = (await find(client, query="녹차단서"))["results"]
        assert hit["snippet"] == "<mark>녹차</mark><mark>단서</mark> 안내 &lt;b&gt;굵게&lt;/b&gt; &amp; 끝"

    api(run)


def test_archive_chunk_path_matches_stored_tokens_without_the_title(api, archive_docs, monkeypatch):
    install(monkeypatch)

    async def run(client, conn):
        async def versions(query, **params):
            return [(r["doc_id"], r["doc_version"]) for r in (await find(client, query=query, **params))["results"]]

        assert await versions("백두산 한라산") == [("AX-CN-SPLIT", "v2.0")]  # 토큰이 두 청크에 흩어짐. 한쪽만 있는 판은 안 나옴
        # 조사 붙은 말: 원문 전문 검색 · 글자 조각으로는 안 맞고, 저장된 청크 토큰으로 맞음
        raw = await conn.fetchrow("SELECT to_tsvector('simple', raw_markdown) @@ plainto_tsquery('simple', '정산을'),"
                                  " raw_markdown %> '정산을' FROM document_version WHERE doc_id='AX-CN-JOSA'")
        assert tuple(raw) == (False, False)
        assert await versions("정산을", doc_id="AX-CN-JOSA") == [("AX-CN-JOSA", "v2.0")]
        # 그 판 제목(머리말 title, 없으면 문서 제목)에만 있는 말은 안 나오고, 절 이름의 말은 나옴
        assert await versions("지리산") == [] and await versions("계룡산") == []
        assert await versions("속리산") == [("AX-CN-SECTION", "v2.0")]
        # 이름이 바뀐 문서의 지난 판: 그 판 머리말 title(덕유산)로 경계를 셈. 지금 문서 제목(… 치악산)으로 세면 본문의 치악산이 빠짐
        assert await versions("치악산", doc_id="AX-CN-RENAMED") == [("AX-CN-RENAMED", "v1.0")]
        assert await versions("덕유산", doc_id="AX-CN-RENAMED") == []
        # 제목 끝과 다음 줄에 걸친 사용자 사전 용어(남는 어긋남): 합쳐진 토큰은 본문으로 세고, 뒤 위치는 밀리지 않음
        assert "온보딩체크리스트" in tsv_source("신입 온보딩", "체크리스트 안내", "서류 제출").split()
        assert await versions("온보딩 체크리스트", doc_id="AX-CN-SPAN") == [("AX-CN-SPAN", "v2.0")]
        assert await versions("안내", doc_id="AX-CN-SPAN") == [("AX-CN-SPAN", "v2.0")]
        assert await versions("신입", doc_id="AX-CN-SPAN") == []
        # 토큰이 빈 질의(동사만): 고치기 전 후보 SQL(청크 유무와 관계없이 원문)로 청크가 있는 현행 판도 찾음
        assert tokenize_ko("닫았다") == []
        assert await versions("닫았다", doc_id="AX-CN-VERB") == [("AX-CN-VERB", "v2.0")]
        # 질의 글자가 청크 본문에 그대로 없으면(전각) 본문 앞부분
        wide, = (await find(client, query="abcde", doc_id="AX-CN-WIDE"))["results"]
        assert wide["snippet"] == "ＡＢＣＤＥ 표기"

    api(run)


def test_archive_chunk_versions_come_first_and_fill_limit_past_header_failures(api, archive_docs, monkeypatch):
    install(monkeypatch)
    real, calls = archive.text_hits, []

    async def text_hits(*args):
        calls.append(args[-2])  # 원문 경로에 남은 limit
        return await real(*args)

    monkeypatch.setattr(archive, "text_hits", text_hits)

    async def run(client, conn):
        # 앞 순위 청크 후보(머리말 A급)가 머리말 판정에서 빠져도 다음 후보로 limit 이 참
        ranked = await conn.fetch("SELECT doc_id FROM chunk WHERE doc_id IN ('AX-CN-TOP-A', 'AX-CN-NEXT')"
                                  " ORDER BY ts_rank_cd(tsv, '설악산'::tsquery) DESC")
        assert [r["doc_id"] for r in ranked] == ["AX-CN-TOP-A", "AX-CN-NEXT"]
        assert [r["doc_id"] for r in (await find(client, query="설악산", limit=1))["results"]] == ["AX-CN-NEXT"]
        # 청크가 있는 판만으로 limit 이 차면 원문 경로를 돌리지 않고, 돌려도 앞부분은 같음. 청크 없는 옛 판은 원문 점수가 높아도 뒤
        calls.clear()
        two = [(r["doc_id"], r["doc_version"]) for r in (await find(client, query="금강산", limit=2))["results"]]
        assert two == [("AX-CN-FILL-B", "v2.0"), ("AX-CN-FILL-A", "v2.0")] and calls == []
        three = [(r["doc_id"], r["doc_version"]) for r in (await find(client, query="금강산", limit=3))["results"]]
        assert three == [*two, ("AX-CN-FILL-OLD", "v1.0")] and calls == [1]

    api(run)


def test_archive_search_plans_with_values_on_repeated_runs(test_dsn, archive_docs, monkeypatch):
    """같은 연결에서 같은 질의를 6번 넘게 돌려도 값 없이 짠 일반 계획을 쓰지 않음. C-1 실측에서 일반 계획은 지난 판 원문 부분 GIN 을
    버리고 청크 경로 집계를 중첩 반복으로 돌려 드문 말 0.05→3.2초, 흔한 말 0.3→38초가 됨. 시간 기준은 흔들리고 계획 모양은
    통계 · 시험 DB 설정(enable_seqscan off)에 따라 달라서, 검색 트랜잭션 안의 설정과 준비 문장별 일반 계획 실행 수를 봄."""
    real, modes = archive.text_hits, []

    async def text_hits(conn, *args):
        modes.append(await conn.fetchval("SHOW plan_cache_mode"))
        return await real(conn, *args)

    monkeypatch.setattr(archive, "text_hits", text_hits)
    ctx = AuthContext(principal_type="user", user_id=UUID(int=11), status="ACTIVE", role="EMPLOYEE",
                      active_pack="it_service", snapshot_at=datetime.now(UTC))

    async def run():
        pool = await asyncpg.create_pool(test_dsn, min_size=1, max_size=1)  # 모든 검색이 같은 연결 · 같은 준비 문장
        try:
            for _ in range(7):  # 청크 경로(지난 판 청크 하나)가 limit 을 못 채워 원문 경로도 돎
                found = (await archive.search(pool, ArchiveQuery(ArchiveSearchRequest(query="녹차단서", limit=5), "t", tuning=TUNING), default_reader(ctx))).results
                assert [(hit.doc_id, hit.doc_version) for hit in found] == [("AX-CN-OPEN", "v1.0")]
            async with pool.acquire() as conn:
                return await conn.fetch("SELECT generic_plans, custom_plans FROM pg_prepared_statements WHERE"
                                        " (statement LIKE '%WITH terms AS MATERIALIZED%' OR statement LIKE '%WITH chunkless AS MATERIALIZED%')"
                                        " AND statement NOT LIKE '%pg_prepared_statements%'")  # 이 조회 자신은 뺌
        finally:
            await pool.close()

    plans = asyncio.run(run())
    assert modes == ["force_custom_plan"] * 7  # 이 검색의 트랜잭션 안에서만(SET LOCAL)
    assert [(p["generic_plans"], p["custom_plans"] >= 7) for p in plans] == [(0, True), (0, True)]  # 청크 경로 · 원문 경로 문장


def _scans(plan: dict, cte: str) -> list[int]:
    """`cte` 를 읽는 자리마다 처음부터 다시 읽은 횟수."""
    own = [plan["Actual Loops"]] if plan.get("CTE Name") == cte else []
    return own + [loops for child in plan.get("Plans", ()) for loops in _scans(child, cte)]


def test_a_common_word_reads_the_hits_once_and_not_once_per_version(test_dsn, archive_docs):
    """많은 판이 가진 낱말 하나: 맞은 판마다 맞은 조각을 처음부터 다시 읽으면 판 7,000개에서 0.5초가 35초가 됨. 시간은 흔들려 계획을 봄."""
    ctx = AuthContext(principal_type="user", user_id=UUID(int=11), status="ACTIVE", role="EMPLOYEE",
                      active_pack="it_service", snapshot_at=datetime.now(UTC))

    async def run():
        conn = await asyncpg.connect(test_dsn)
        undo = conn.transaction()
        await undo.start()
        try:
            for n in range(40):
                await add_document(conn, f"AX-MANY-{n:02d}", published="두루미 안내", archived=front("두루미 안내"), archived_chunks=True)
            await conn.execute("ANALYZE document, document_version, chunk, chunk_history")
            await conn.execute("SET LOCAL enable_seqscan = on; SET LOCAL enable_sort = on; SET LOCAL plan_cache_mode = force_custom_plan")
            sql, args = render(archive.CHUNK_SQL, where=archive.archive_where(ArchiveSearchRequest(query="두루미"), default_reader(ctx), today_kst()), lexemes=["두루미"])
            plan = json.loads(await conn.fetchval("EXPLAIN (ANALYZE, FORMAT JSON) " + sql, *args))[0]["Plan"]
            return len(await conn.fetch(sql, *args)), _scans(plan, "hits")
        finally:
            await undo.rollback()
            await conn.close()
    assert asyncio.run(run()) == (80, [1, 1])


async def capture_plan(conn, query, output):
    await conn.execute(
        "INSERT INTO document_version(doc_id,doc_version,raw_markdown,content_hash,version_status)"
        " SELECT 'AX-FUZZY', 'v0.'||n, 'unrelated content '||n, repeat('1',64), 'archived'"
        " FROM generate_series(10, 1010) AS n"
    )
    await conn.execute("ANALYZE document_version")
    ctx = AuthContext(principal_type="user", user_id=UUID(int=11), status="ACTIVE", role="EMPLOYEE",
                      active_pack="it_service", snapshot_at=datetime.now(UTC))
    sql, args = archive.candidate_query(ArchiveSearchRequest(query=query), default_reader(ctx), today_kst())
    async with conn.transaction():
        await conn.execute("SET LOCAL enable_seqscan = on; SET LOCAL enable_sort = on")
        plan = json.loads(await conn.fetchval("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + sql, *args))
    ctype = await conn.fetchval("SELECT datctype FROM pg_database WHERE datname=current_database()")
    output.write_text(json.dumps({"query": query, "ctype": ctype, "plan": plan}, ensure_ascii=False, indent=2))


def test_archive_authentication_and_validation_precede_counter_and_search(api, monkeypatch):
    real_create = main.create_app
    limiter, backend = AsyncMock(), AsyncMock()
    monkeypatch.setattr(rate_limits, "enforce", limiter)
    monkeypatch.setattr(archive, "search", backend)

    async def fake_auth(request: Request):
        ctx = AuthContext(principal_type="user", user_id=UUID(int=11), status="ACTIVE", role="EMPLOYEE",
                          active_pack="it_service", snapshot_at=datetime(2026, 12, 4, tzinfo=UTC))
        change = {
            "anon": {"principal_type": "anonymous"}, "system": {"principal_type": "system"},
            "pending": {"status": "PENDING"}, "revision": {"status": "REVISION_REQ"}, "rejected": {"status": "REJECTED"},
            "no-user": {"user_id": None}, "uuid-text": {"user_id": str(ctx.user_id)}, "no-status": {"status": None},
            "unknown-status": {"status": "UNKNOWN"}, "no-role": {"role": None},
            "active": {},
        }[request.headers["x-archive-actor"]]
        return ctx.model_copy(update=change)

    def create_app():
        app = real_create()
        app.dependency_overrides[get_auth_context] = fake_auth
        return app

    monkeypatch.setattr(main, "create_app", create_app)

    async def run(client, _):
        for actor, status, code in (
            ("anon", 401, "UNAUTHENTICATED"), ("system", 401, "UNAUTHENTICATED"),
            ("pending", 403, "ACCOUNT_PENDING"), ("revision", 403, "ACCOUNT_PENDING"), ("rejected", 403, "ACCOUNT_REJECTED"),
            *((actor, 503, "SERVICE_UNAVAILABLE") for actor in ("no-user", "uuid-text", "no-status", "unknown-status", "no-role")),
        ):
            r = await client.post(PATH, json={"query": TERM}, headers={"x-archive-actor": actor})
            assert (r.status_code, r.json()["error"]["code"]) == (status, code)
            assert r.json()["error"]["trace_id"].startswith("arch-")
        for change in (
            {"query": " \t"}, {"query": TERM + "\x00"}, {"query": "가" * 201}, {"doc_id": "AX\x00"},
            {"as_of_date": "2026-2-01"}, {"as_of_date": "2026-02-29"}, {"as_of_date": 1800000000},
            {"as_of_date": "2026-01-01T00:00:00"}, {"limit":0}, {"limit":51}, {"limit":"1"},
        ):
            r = await client.post(PATH, json={"query": TERM, **change}, headers={"x-archive-actor": "active"})
            assert (r.status_code, r.json()["error"]["code"]) == (422, "VALIDATION_FAILED"), r.text
        limiter.assert_not_awaited()
        backend.assert_not_awaited()

    api(run)


@pytest.mark.parametrize("snippet_chars", [50, 200, 1000])
def test_the_excerpt_of_a_version_without_chunks_has_the_length_the_company_set(with_pool, archive_docs, snippet_chars):
    async def run(pool):
        who = default_reader(AuthContext(principal_type="user", status="ACTIVE", dept_code="FIN", role="EMPLOYEE", active_pack="it_service", snapshot_at=datetime.now(UTC)))
        found = await archive.search(pool, ArchiveSearchRequest(query="긴글표식 정산기한", limit=10), who, "t", snippet_chars)
        assert {hit.doc_id for hit in found.results} == set(LONG_TEXTS)
        for hit in found.results:
            shown = unescape(re.sub(r"</?mark>", "", hit.snippet)).strip("…")
            at_an_edge = hit.doc_id != "AX-LEN-MID"  # 글의 처음이나 끝이면 한쪽만 보임(청크 발췌와 같음)
            assert (snippet_chars // 2 if at_an_edge else snippet_chars) <= len(shown) <= snippet_chars, (hit.doc_id, len(shown))
            assert "<mark>" in hit.snippet and "<script>" not in hit.snippet, hit.doc_id
    with_pool(run)
