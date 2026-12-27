"""법이 바뀌면 그 법을 가리키는 사내 규정의 소관 부서장에게 물을 할 일(시나리오 v2.5 151줄: 본문은 저절로 고치지 않음). 사람이 한 일이 아니라 이벤트 로그에 쓰지 않음.

- 사내 공식 사규(`source_tier = 1`)만: 점검은 자사 문서에만(서비스 기획서 v2.0 55줄).
- 문서의 지금 판이 시행된 뒤에 바뀌는 것만: 바뀐 법에 맞춰 이미 고쳐 올린 사규는 뺌.
- 문서 · 법마다 하나만 엶: 이미 시행된 것 가운데 가장 나중 것, 그것에 답했으면 다음 시행분. 먼 미래의 판은 그 차례가 와야 엶.
  조문은 마지막으로 답한 변경 뒤에 바뀐 것을 모두 적음.
- 판이 들어온 날 열어 시행 전에 고칠 시간을 줌. 답한 것은 다시 열지 않음.
"""
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from itertools import pairwise
from typing import NamedTuple
from uuid import UUID

from rag_shared.current_version import current_predicate
from rag_shared.knowledge_tasks import DOCUMENT_LAW, LAW_KIND, replace_tasks
from rag_shared.laws import DOC_CODE, REFERENCES, article_name, split_articles
from rag_shared.policy.protection_sql import derivable_sql
from rag_shared.sql import render

_LINKED_SQL = """
SELECT ka.object_key AS law, d.doc_id, d.dept_owner, v.effective_from, array_agg(ka.object_reference_code) AS codes
FROM knowledge_assertion ka JOIN document d ON d.doc_id = ka.source_doc_id JOIN document_version v ON v.version_id = ka.evidence_version_id
WHERE ka.relation_type = {references} AND ka.source_type = 'rule' AND ka.status = 'approved' AND ka.is_active AND d.source_tier = 1 AND {current} AND {derivable}
GROUP BY ka.object_key, d.doc_id, d.dept_owner, v.effective_from ORDER BY ka.object_key, d.doc_id
"""
_VERSIONS_SQL = """
SELECT law_version_id, effective_from, effective_to, content_markdown FROM law_reference WHERE doc_code = $1 AND status = 'active' ORDER BY effective_from, law_version
"""


@dataclass(frozen=True)
class Change:
    """법 하나가 바뀌는 날. `articles` 는 앞 판과 다른 조문(폐지면 빔)."""
    law_version_id: UUID
    on: date
    articles: tuple[str, ...]
    ended: bool = False

    def touches(self, cited: Collection[str]) -> tuple[str, ...]:
        """`cited`(빈 것은 법 전체) 가운데 바뀐 조문."""
        return tuple(article for article in self.articles if not cited or article in cited)


class Asked(NamedTuple):
    target_id: str
    change: Change
    articles: tuple[str, ...]


def _articles(markdown: str) -> dict[str, list[tuple[str, str]]]:
    found: dict[str, list[tuple[str, str]]] = {}
    for heading, text in split_articles(markdown):
        found.setdefault(article_name(heading)[0], []).append((heading, text))
    return found


def changes_of(versions: Sequence[Mapping]) -> list[Change]:
    """시행일 순의 쓰는 판들 → 이웃한 두 판의 차이. 마지막 판에 끝이 있으면 그다음 날 폐지."""
    texts, found = [_articles(row["content_markdown"]) for row in versions], []
    for (before, after), row in zip(pairwise(texts), versions[1:]):
        changed = tuple(name for name in dict.fromkeys((*after, *before)) if before.get(name) != after.get(name))
        found.append(Change(row["law_version_id"], row["effective_from"], changed))
    if versions and versions[-1]["effective_to"] is not None:
        found.append(Change(versions[-1]["law_version_id"], versions[-1]["effective_to"] + timedelta(days=1), (), ended=True))
    return found


def ask_about(doc: Mapping, changes: Sequence[Change], answered: Collection[str], today: date) -> Asked | None:
    """이 문서에 지금 물을 것 하나."""
    cited = {code.partition("#")[2] for code in doc["codes"]}
    cited = set() if "" in cited else cited  # 법 이름만 적은 곳이 있으면 법 전체
    after = [Asked(f"{doc['doc_id']} {change.law_version_id}{' end' if change.ended else ''}", change, change.touches(cited)) for change in changes if change.on > doc["effective_from"]]
    asked = [item for item in after if item.articles or item.change.ended]
    due, ahead = [n for n, item in enumerate(asked) if item.change.on <= today], [n for n, item in enumerate(asked) if item.change.on > today]
    place = next((n for n in (*due[-1:], *ahead[:1]) if asked[n].target_id not in answered), None)
    if place is None:
        return None
    last = max((n for n in range(place) if asked[n].target_id in answered), default=-1)
    return asked[place]._replace(articles=_all_changed(asked[last + 1:place + 1]))


def _all_changed(asked: Sequence[Asked]) -> tuple[str, ...]:
    """마지막으로 답한 변경 뒤로 바뀐 조문 모두: 답하기 전에 다음 판에 밀려난 것도 빠지지 않게. 폐지면 볼 조문이 없음."""
    return () if asked[-1].change.ended else tuple(dict.fromkeys(article for item in asked for article in item.articles))


async def ask_about_laws(conn, today: date) -> int:
    """물을 것을 지금의 법령과 문서에 맞춤: 더는 안 맞는 것은 닫고 없는 것을 엶. 지금 열려 있는 수."""
    sql, args = render(_LINKED_SQL, references=REFERENCES, current=current_predicate(today), derivable=derivable_sql())
    linked = await conn.fetch(sql, *args)
    answered = {row["target_id"] for row in await conn.fetch("SELECT target_id FROM review_task WHERE task_type = $1 AND target_type = $2 AND status IN ('approved', 'rejected')", LAW_KIND, DOCUMENT_LAW)}
    changes = {law: changes_of(await conn.fetch(_VERSIONS_SQL, law)) for law in {row["law"] for row in linked}}
    rows = []
    for doc in linked:
        if asked := ask_about(doc, changes[doc["law"]], answered, today):
            rows.append((asked.target_id, doc["dept_owner"], "law_ended" if asked.change.ended else "law_changed", {
                "docs": [doc["doc_id"]], "versions": {}, "law": doc["law"].removeprefix(DOC_CODE), "law_version_id": str(asked.change.law_version_id),
                "effective_from": asked.change.on.isoformat(), "articles": list(asked.articles)}))
    async with conn.transaction():
        await replace_tasks(conn, DOCUMENT_LAW, rows)
    return len(rows)
