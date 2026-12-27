"""문서가 가리키는 법령과, 바뀐 법을 묻는 할 일에 보일 것. 법령은 공개 자료이고 문서를 볼 수 있는 사람에게는 본문에 이미 있는 말이라 가리지 않음(부르는 쪽이 문서를 볼 수 있는지 먼저 봄)."""
import re
from collections.abc import Mapping
from datetime import date
from typing import Any
from uuid import UUID

from rag_api.contracts.documents import LawReference
from rag_api.knowledge.department_contracts import LawChange
from rag_api.knowledge_engine.pg_backend import law_current
from rag_shared.laws import DOC_CODE, REFERENCES, source_url
from rag_shared.sql import render

# 이 판에서 찾은 켜진 관계 가운데 그날 시행 중인 판이 있는 법만
REFERENCES_SQL = """
SELECT DISTINCT ka.object_key AS law, lr.title, ka.object_reference_code AS code
FROM knowledge_assertion ka JOIN law_reference lr ON lr.doc_code = ka.object_key
WHERE ka.source_doc_id = {doc_id} AND ka.evidence_version_id = {version_id} AND ka.relation_type = {references} AND ka.status = 'approved' AND ka.is_active AND {in_force}
ORDER BY lr.title, law
"""


def _in_order(article: str) -> list[int]:
    return [int(number) for number in re.findall(r"\d+", article)]


async def references_of(conn, doc_id: str, version_id: UUID, today: date) -> list[LawReference]:
    sql, args = render(REFERENCES_SQL, doc_id=doc_id, version_id=version_id, references=REFERENCES, in_force=law_current(today))
    found: dict[str, LawReference] = {}
    for row in await conn.fetch(sql, *args):
        law = found.setdefault(row["law"], LawReference(law_id=row["law"].removeprefix(DOC_CODE), title=row["title"], articles=[]))
        if article := row["code"].partition("#")[2]:
            law.articles.append(article)
    for law in found.values():
        law.articles.sort(key=_in_order)
    return list(found.values())


async def change_of(conn, payload: Mapping[str, Any], reason: str) -> LawChange:
    row = await conn.fetchrow("SELECT doc_code, law_version, title FROM law_reference WHERE law_version_id = $1", UUID(payload["law_version_id"]))
    return LawChange(law_id=payload["law"], title=row["title"], effective_from=date.fromisoformat(payload["effective_from"]), ended=reason == "law_ended",
                     articles=payload["articles"], source_url=source_url(row["doc_code"], row["law_version"]))
