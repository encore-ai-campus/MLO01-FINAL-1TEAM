"""법령 조회 API: 실제 앱 · 실제 PG. 줄과 청크는 동기화와 같은 함수(`chunk_markdown`)로 만들어 넣음."""
import dataclasses
import logging
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import asyncpg
import pytest
from fakes import cut_by, tiny_tokenizer_path
from integration_accounts import LOGIN
from integration_common import FakeEmbedder, fake_vec
from requester import headers, install

from rag_api.knowledge_engine import pg_backend
from rag_api.laws import service
from rag_shared.chunking import chunk_markdown
from rag_shared.current_version import today_kst
from rag_shared.embed_tokens import load_tokenizer
from rag_shared.policy_settings import parse_setting
from rag_shared.tokenize import tsv_source

LAWS = "/api/v1/laws"
STAFF = headers(LOGIN["fin"])
TODAY = today_kst()
TOKENIZER = load_tokenizer(tiny_tokenizer_path())
LONG = "\n".join(f"{n}. 별빛나루 절차의 {n}번째 항목은 담당 부서가 확인하고 기록을 남긴다." for n in range(1, 60))


def day(offset):
    return TODAY + timedelta(days=offset)


def text_of(*articles):
    return "# 시험법\n\n## 제1장 총칙\n\n" + "\n\n".join(f"### {name}\n{text}" for name, text in articles) + "\n"


NOW = text_of(("제1조 (목적)", "제1조(목적) 이 법은 별빛나루의 기준을 정한다."), ("제2조 (정의)", "제2조(정의) 달무리표란 신청서를 말한다."),
              ("제2조의2 (해오름휴가)", "제2조의2(해오름휴가) 해오름휴가는 열흘로 한다."), ("제3조 (절차)", f"제3조(절차)\n{LONG}"))
NEXT = NOW.replace("열흘", "스무날")
LAW, GONE, RULE, CELL, WHOLE = "LAW-API-990001", "LAW-API-990002", "LAW-API-ADM-91", "LAW-API-ADM-92", "LAW-API-ADM-93"
ROWS = [  # (doc_code, 판, 시행일, 끝, 상태, 글)
    (LAW, f"{day(-400):%Y%m%d}-11", day(-400), day(-11), "active", NOW.replace("열흘", "닷새")),
    (LAW, f"{day(-10):%Y%m%d}-12", day(-10), day(29), "active", NOW),
    (LAW, f"{day(30):%Y%m%d}-13", day(30), None, "active", NEXT),
    (LAW, f"{day(30):%Y%m%d}-10", day(30), day(29), "repealed", NEXT.replace("스무날", "가려진 날")),
    (GONE, f"{day(-400):%Y%m%d}-21", day(-400), day(-1), "active", text_of(("제1조 (해오름휴가)", "해오름휴가를 없앤 법."))),
    (RULE, f"{day(-10):%Y%m%d}-31", day(-10), None, "active", text_of(("제4-5조 (물안개표)", "제4-5조(물안개표) 물안개표는 두 장을 낸다."))),
    (CELL, f"{day(-10):%Y%m%d}-32", day(-10), None, "active", "# 시험지침\n\n### Ⅱ (정의)\n솔바람지표란 비율이다.\n"),
    (WHOLE, f"{day(-10):%Y%m%d}-33", day(-10), None, "active", "# 시험고시\n\n### 본문\n은모래기준을 고시한다.\n"),
    ("LAW-API-77-P01", "v1.0", day(-10), None, "active", text_of(("제9조 (해오름휴가)", "해오름휴가 옛 팩의 조문."))),
]


async def _put(conn, code, version, start, end, status, markdown):
    title, number = markdown.splitlines()[0][2:], uuid4()
    await conn.execute("INSERT INTO law_reference (law_version_id, doc_code, law_version, title, effective_from, effective_to, content_markdown, status)"
                       " VALUES ($1, $2, $3, $4, $5, $6, $7, $8)", number, code, version, title, start, end, markdown, status)
    chunks = chunk_markdown({"doc_id": code, "title": title, "doc_version": version}, markdown, cut_by(TOKENIZER, 700))
    await conn.executemany(
        "INSERT INTO law_chunk (law_chunk_id, law_version_id, doc_code, chunk_index, section_path, content, tsv, embedding)"
        " VALUES ($1, $2, $3, $4, $5, $6, to_tsvector('simple', $7), $8::halfvec)",
        [(c.chunk_id, number, code, i, c.section_path, c.content, tsv_source(title, c.section_path, c.content), str(fake_vec(c.embed_text)))
         for i, c in enumerate(chunks, 1)])
    return chunks


@pytest.fixture
def laws(api, monkeypatch):
    """`laws(async fn(get))`: 위의 줄을 넣고 앱을 띄움. `await get(경로, **물음)` 은 응답."""
    install(monkeypatch)

    def run(check, embedder=None, enabled=True, limiter=None):
        async def go(client, conn):
            policy = parse_setting("law_sync", {"enabled": enabled, "extra_law_ids": [], "excluded_law_ids": []})
            state = client._transport.app.state
            state.settings_snapshot = dataclasses.replace(state.settings_snapshot, law_sync=policy)
            state.rate_limiter = limiter

            async def get(path="", headers=STAFF, **query):
                return await client.get(LAWS + path, params={k: str(v) for k, v in query.items()}, headers=headers)
            try:
                for row in ROWS:
                    await _put(conn, *row)
                await check(get)
            finally:
                await conn.execute("DELETE FROM law_reference WHERE doc_code = ANY($1::text[])", [r[0] for r in ROWS])
        api(go, embedder=embedder)
    return run


def found(res):
    assert res.status_code == 200, res.text
    return [(law["law_id"], law["article"]) for law in res.json()["laws"]]


def test_article_of_the_version_in_force_on_the_day(laws):
    async def check(get):
        for on, word in ((None, "열흘"), (TODAY, "열흘"), (day(-10), "열흘"), (day(-11), "닷새"), (day(29), "열흘"), (day(30), "스무날"), (day(4000), "스무날")):
            res = await get(q="해오름휴가", **({"as_of_date": on} if on else {}))
            assert ("990001", "제2조의2") in found(res)
            body = res.json()
            hit = next(law for law in body["laws"] if law["law_id"] == "990001")
            assert word in hit["text"] and hit["heading"] == "해오름휴가" and hit["text"].startswith("제2조의2(해오름휴가)")
            assert "달무리표" not in hit["text"]  # 같은 조각에 묶인 다른 조문은 섞이지 않음
            assert body["as_of_date"] == (on or TODAY).isoformat() and body["source"] == "법제처 국가법령정보센터"
            assert not [law for law in body["laws"] if "옛 팩" in law["text"] or "가려진" in law["text"]]
            assert ("990002" in [law["law_id"] for law in body["laws"]]) == (on is not None and on < TODAY)  # 폐지 전 날짜에만
        assert res.headers["cache-control"] == "private, no-store" and body["trace_id"].startswith("law-")
        assert hit["source_url"] == f"https://www.law.go.kr/LSW/lsInfoP.do?lsiSeq=13&efYd={day(30):%Y%m%d}"
        assert (hit["effective_from"], hit["effective_to"], hit["title"]) == (day(30).isoformat(), None, "시험법")
    laws(check)


def test_an_article_split_into_chunks_comes_once_and_whole(laws):
    async def check(get):
        res = await get(q="별빛나루 절차의 항목", limit=20)
        assert found(res).count(("990001", "제3조")) == 1
        assert next(law for law in res.json()["laws"] if law["article"] == "제3조")["text"] == f"제3조(절차)\n{LONG}"
        assert len(found(await get(q="별빛나루 절차의 항목", limit=1))) == 1
    laws(check)


def test_rules_and_what_is_known_about_the_future(laws):
    async def check(get):
        for word, article, heading, number in (("물안개표", "제4-5조", "물안개표", "91"), ("솔바람지표", "Ⅱ", "정의", "92"), ("은모래기준", "본문", "", "93")):
            body = (await get(q=word, limit=1)).json()
            assert [(law["law_id"], law["article"], law["heading"]) for law in body["laws"]] == [(f"ADM-{number}", article, heading)]
            assert body["future_known"] is False  # 행정규칙이 하나라도 있으면
            view = (await get(f"/ADM-{number}")).json()
            assert [(a["article"], a["heading"]) for a in view["articles"]] == [(article, heading)] and view["future_known"] is False
        assert (await get(q="해오름휴가", limit=1)).json()["future_known"] is True
        assert (await get("/990001")).json()["future_known"] is True
    laws(check)


def test_future_is_unknown_when_the_company_turned_the_sync_off(laws):
    async def check(get):
        assert (await get(q="해오름휴가", limit=1)).json()["future_known"] is False
        assert (await get("/990001")).json()["future_known"] is False
    laws(check, enabled=False)


def test_whole_law_on_a_day_and_its_versions(laws):
    async def check(get):
        for on, word in ((day(-10), "열흘"), (day(-11), "닷새"), (day(30), "스무날")):
            body = (await get("/990001", as_of_date=on)).json()
            assert [a["article"] for a in body["articles"]] == ["제1조", "제2조", "제2조의2", "제3조"] and word in body["articles"][2]["text"]
            assert [v["state"] for v in body["versions"]] == ["past", "in_force", "scheduled"]  # 기준일이 아니라 오늘 기준
        assert body["versions"][1] == {"effective_from": day(-10).isoformat(), "effective_to": day(29).isoformat(), "state": "in_force"}
        assert list(body) == ["law_id", "title", "effective_from", "effective_to", "articles", "versions", "future_known", "source", "source_url", "trace_id"]
        assert (await get("/990002", as_of_date=day(-1))).status_code == 200
        for path, query in (("/990002", {}), ("/990001", {"as_of_date": day(-401)}), ("/999999", {}), ("/ADM-1", {})):
            res = await get(path, **query)
            assert (res.status_code, res.json()["error"]["code"]) == (404, "NOT_FOUND")
    laws(check)


def test_wrong_requests_and_requesters_are_refused(laws):
    async def check(get):
        for path, query in (("", {}), ("", {"q": " "}), ("", {"q": "가", "as_of_date": "2027-2-1"}), ("", {"q": "가", "as_of_date": "2027-02-30"}),
                            ("", {"q": "가", "as_of_date": "1767225600"}), ("", {"q": "가", "limit": 0}), ("", {"q": "가\x00"}), ("", {"q": "가", "date": "2027-02-01"}),
                            ("/990001", {"as_of_date": "오늘"}), ("/77-P01", {}), ("/1872", {}), ("/ADM-091", {})):
            assert (await get(path, **query)).status_code == 422, (path, query)
        for path, query in (("", {"q": "해오름휴가"}), ("/990001", {})):
            assert (await get(path, headers={}, **query)).status_code == 401
            assert (await get(path, headers=headers(LOGIN["pending"]), **query)).status_code == 403
    laws(check)


def test_without_the_embedding_server_the_words_still_find_it(laws, caplog):
    async def check(get):
        with caplog.at_level(logging.INFO):
            res = await get(q="해오름휴가")
        assert res.json()["status"] == {"complete": True, "is_fallback": True, "reason_codes": ["EMBEDDING_UNAVAILABLE"]}
        assert ("990001", "제2조의2") in found(res)
        assert not [r for r in caplog.records if "해오름" in r.getMessage() and r.name != "httpx"]
    laws(check, embedder=FakeEmbedder(fail=ConnectionError("임베딩 서버 없음")))


def test_a_dead_law_index_is_a_fallback_and_both_dead_is_503(laws, monkeypatch):
    async def check(get):
        async def down(*args, **kwargs):
            raise asyncpg.ConnectionDoesNotExistError("끊김")
        monkeypatch.setattr(pg_backend, "_vector_fetch", down)
        assert (await get(q="해오름휴가")).json()["status"]["reason_codes"] == ["EMBEDDING_UNAVAILABLE"]
        monkeypatch.setattr(pg_backend, "_fetch_with", down)
        assert (await get(q="해오름휴가")).status_code == 503
    laws(check)


def test_every_call_on_a_connection_is_planned_with_its_own_values(laws, test_dsn):
    """PostgreSQL 이 여섯 번째부터 값을 모르는 계획으로 바꾸면 색인을 버려, 오래 쓴 연결에서만 수백 배 느려짐."""
    async def check(get):
        async with asyncpg.create_pool(test_dsn, min_size=1, max_size=1) as pool:
            index = pg_backend.PgLawIndex(pool)
            for numbered in (False, True):
                for _ in range(10):
                    assert await index.keyword(TODAY, "해오름휴가", 15, numbered=numbered)
                    assert await index.vector(TODAY, fake_vec("해오름휴가"), 15, numbered=numbered)
            plans = await pool.fetch("SELECT generic_plans, custom_plans FROM pg_prepared_statements WHERE statement LIKE $1", "%FROM law_chunk%")
            assert [tuple(p) for p in plans] == [(0, 10)] * 4
    laws(check)


def test_finding_counts_as_a_search_and_viewing_as_a_document(laws):
    class Full:
        """`feature` 의 한도만 다 씀."""
        async def consume(self, feature, ctx, host):
            over = feature == self.feature
            return (SimpleNamespace(daily_alert=False, repeated_alert=False, retry_after=30 if over else None, retry_at=0),
                    SimpleNamespace(kind="user"))
    full = Full()

    async def check(get):
        for full.feature, find, view in (("search", 429, 200), ("document", 200, 429)):
            assert (await get(q="해오름휴가")).status_code == find and (await get("/990001")).status_code == view
    laws(check, limiter=full)


def test_a_version_replaced_between_the_search_and_the_reading_is_left_out(laws, test_dsn, monkeypatch):
    """새 판의 글에 옛 조각의 조문 이름을 붙이지 않음."""
    read = service._in_force

    async def replaced_first(conn, codes, on):
        other = await asyncpg.connect(test_dsn)
        await other.execute("UPDATE law_reference SET law_version = split_part(law_version, '-', 1) || '-19'"
                            " WHERE doc_code = $1 AND law_version LIKE '%-12'", LAW)
        await other.close()
        return await read(conn, codes, on)

    async def check(get):
        assert ("990001", "제2조의2") in found(await get(q="해오름휴가"))
        monkeypatch.setattr(service, "_in_force", replaced_first)
        after = await get(q="해오름휴가")
        assert "990001" not in [number for number, _ in found(after)]
    laws(check)
