"""조문 찾기 · 조문 보기. 찾기는 "관련 법령"과 같은 색인을 기준일로 부르고, 조각이 아니라 판 원문의 조문을 돌려줌."""
import asyncio
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date

from rag_api.contracts.common import ApiError, Status
from rag_api.contracts.laws import LawArticle, LawHit, LawPeriod, LawResponse, LawSearchQuery, LawSearchResponse
from rag_api.knowledge_engine.engine import KnowledgeEngine
from rag_api.knowledge_engine.laws import LAW_TOP_K, LawQuery
from rag_api.knowledge_engine.pg_backend import law_current
from rag_api.knowledge_engine.ports import LawRow
from rag_shared.current_version import today_kst
from rag_shared.laws import DOC_CODE, RULE, SOURCE, article_name, source_url, split_articles
from rag_shared.sql import render
from rag_shared.tokenize import tokenize_ko

IN_FORCE_SQL = """
SELECT doc_code, law_version, title, effective_from, effective_to, content_markdown FROM law_reference lr
WHERE {where} AND doc_code = ANY({codes}::text[])
"""
PERIODS_SQL = """
SELECT effective_from, effective_to FROM law_reference WHERE doc_code = $1 AND status = 'active' ORDER BY effective_from
"""


async def _in_force(conn, codes: Sequence[str], on: date) -> dict[str, dict]:
    """그날 시행 중인 판. 법마다 많아야 하나."""
    sql, args = render(IN_FORCE_SQL, where=law_current(on), codes=list(codes))
    return {row["doc_code"]: row for row in await conn.fetch(sql, *args)}


@dataclass(frozen=True)
class LawVersion:
    """법 하나의 그날 시행 중인 판과 그 조문 전부."""
    law_id: str
    title: str
    effective_from: date
    effective_to: date | None
    source_url: str
    articles: tuple[LawArticle, ...]


async def load(pool, law_id: str, on: date) -> LawVersion | None:
    """없는 번호이거나 그날 시행 중인 판이 없으면 None."""
    doc_code = f"{DOC_CODE}{law_id}"
    if (row := (await _in_force(pool, [doc_code], on)).get(doc_code)) is None:
        return None
    named = ((*article_name(name), text) for name, text in split_articles(row["content_markdown"]))
    return LawVersion(law_id, row["title"], row["effective_from"], row["effective_to"], source_url(doc_code, row["law_version"]),
                      tuple(LawArticle(article=article, heading=heading, text=text) for article, heading, text in named))


def _future_known(law_id: str) -> bool:
    """행정규칙은 법제처가 시행 예정 판을 주지 않음."""
    return not law_id.startswith(RULE)


def _law_id(doc_code: str) -> str:
    return doc_code.removeprefix(DOC_CODE)


# ---- 찾기

def _articles_of(section_path: str, articles: Sequence[tuple[str, str]]) -> list[tuple[str, str]]:
    """조각에 든 조문. 경로는 `장 > 조문 & 조문 (분할 1/2)` 꼴(`chunk_split.merge_sections` · `chunking`)."""
    return [a for a in articles if re.search(rf"(?:^| > | & ){re.escape(a[0])}(?:$| & | \(분할 \d+/\d+\)$)", section_path)]


def _closest(asked: set[str], articles: Sequence[tuple[str, str]]) -> tuple[str, str]:
    """질문과 낱말이 가장 많이 겹치는 조문. 같으면 첫 조문."""
    if len(articles) == 1:
        return articles[0]
    return max(articles, key=lambda a: len(asked & set(tokenize_ko("\n".join(a)))))


def _hits(query: str, ranked: Sequence[LawRow], versions: dict[str, dict], limit: int) -> list[LawHit]:
    """순위대로 조각마다 조문 하나. 이미 나온 조문은 건너뜀."""
    asked, split, found = set(tokenize_ko(query)), {}, {}
    for row in ranked:
        version = versions.get(row.doc_code)
        if version is None or version["law_version"] != row.law_version:  # 찾은 뒤 판이 바뀜
            continue
        if row.doc_code not in split:
            split[row.doc_code] = split_articles(version["content_markdown"])
        if not (inside := _articles_of(row.section_path, split[row.doc_code])):
            continue
        name, text = _closest(asked, inside)
        article, heading = article_name(name)
        found.setdefault((row.doc_code, name), LawHit(
            law_id=_law_id(row.doc_code), title=version["title"], article=article, heading=heading, text=text,
            effective_from=version["effective_from"], effective_to=version["effective_to"],
            source_url=source_url(row.doc_code, row.law_version)))
        if len(found) == limit:
            break
    return list(found.values())


def _state(row, today: date) -> str:
    if row["effective_from"] > today:
        return "scheduled"
    return "past" if row["effective_to"] and row["effective_to"] < today else "in_force"


@dataclass(frozen=True)
class LawReader:
    """요청 하나. `enabled` 는 회사 설정 `law_sync.enabled`, `similarity_min` 은 `answer_evidence.similarity_min`(관련 법령과 같은 하한),
    `rrf_k` 는 `search_tuning.fusion.rrf_k`."""
    pool: object
    enabled: bool
    similarity_min: float
    rrf_k: int
    trace_id: str

    async def find(self, engine: KnowledgeEngine, asked: LawSearchQuery, pack: str) -> LawSearchResponse:
        on = asked.as_of_date or today_kst()
        # 한 조문이 여러 조각으로 나뉘거나 여러 조문이 한 조각에 묶여 있어 넉넉히 봄
        ranked, status = await engine.find_laws(LawQuery(asked.q, pack, on, max(LAW_TOP_K, 2 * asked.limit), self.similarity_min, self.rrf_k))
        versions = await _in_force(self.pool, list({row.doc_code for row in ranked}), on) if ranked else {}
        laws = await asyncio.to_thread(_hits, asked.q, ranked, versions, asked.limit)  # 토큰화가 이벤트 루프를 막지 않게
        return LawSearchResponse(laws=laws, as_of_date=on, future_known=self.enabled and all(map(_future_known, (law.law_id for law in laws))),
                                 source=SOURCE, status=Status(is_fallback=status.is_fallback, reason_codes=list(status.reason_codes)),
                                 trace_id=self.trace_id)

    async def view(self, law_id: str, as_of_date: date | None) -> LawResponse:
        today = today_kst()
        async with self.pool.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):  # 조문과 판 목록이 같은 때의 것
            law = await load(conn, law_id, as_of_date or today)
            periods = await conn.fetch(PERIODS_SQL, f"{DOC_CODE}{law_id}")
        if law is None:
            raise ApiError(404, "NOT_FOUND", "그 번호의 법령이 없거나 기준일에 시행 중인 판이 없습니다.")
        return LawResponse(**vars(law), versions=[LawPeriod(**dict(row), state=_state(row, today)) for row in periods],
                           future_known=self.enabled and _future_known(law_id), source=SOURCE, trace_id=self.trace_id)
