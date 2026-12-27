"""사규 본문이 가리키는 법령(관계 `references`, 14차 회신 67줄). 게시할 때와 밤(뒤에 들어온 법령 · 옛 문서)에 같은 함수로 맞춤. 조문 그래프와 AGE 에는 넣지 않음."""
import json
from collections.abc import Mapping

from rag_pipeline.rule_rows import RuleRow, SourceVersion, insert_rule_rows
from rag_shared.law_names import LawNames
from rag_shared.laws import DOC_CODE, NUMBERED_SQL, REFERENCES
from rag_shared.policy.protection import withheld
from rag_shared.version_header import body_of

ALIASES_KEY = "law-names"  # pipeline_checkpoint: 법령 번호 → 법제처의 공식 약칭(`law_sync` 가 받은 목록에서)
_SAVE_ALIAS_SQL = """
INSERT INTO pipeline_checkpoint (pipeline_name, metadata_json) VALUES ($1, jsonb_strip_nulls(jsonb_build_object($2::text, $3::text)))
ON CONFLICT (pipeline_name) DO UPDATE SET last_processed_at = now(), metadata_json = (pipeline_checkpoint.metadata_json - $2::text) || EXCLUDED.metadata_json
WHERE pipeline_checkpoint.metadata_json ->> $2::text IS DISTINCT FROM $3::text
"""
# 이 판에서 나온 줄: 조문마다 가장 나중 것(되돌린 판에는 처음 게시한 때의 줄도 남아 있음)
_LINKS_SQL = """
SELECT DISTINCT ON (object_reference_code) object_reference_code AS code, assertion_id, is_active, status = 'revoked' AND approved_by IS NOT NULL AS taken_back
FROM knowledge_assertion WHERE source_doc_id = $1 AND evidence_version_id = $2 AND relation_type = $3 AND source_type = 'rule'
ORDER BY object_reference_code, created_at DESC, assertion_id DESC
"""


async def save_alias(conn, number: str, alias: str | None) -> None:
    await conn.execute(_SAVE_ALIAS_SQL, ALIASES_KEY, number, alias)


async def law_names(conn) -> LawNames:
    """회사가 쓰는 법령(끈 것은 뺌)의 이름. 시행 전이거나 폐지된 것도: 사규는 아직 그 이름을 씀."""
    rows = await conn.fetch("SELECT DISTINCT doc_code, title FROM law_reference WHERE status = 'active' AND doc_code ~ $1", NUMBERED_SQL)
    aliases = await conn.fetchval("SELECT metadata_json::text FROM pipeline_checkpoint WHERE pipeline_name = $1", ALIASES_KEY)
    return LawNames([(row["doc_code"].removeprefix(DOC_CODE), row["title"]) for row in rows], json.loads(aliases or "{}"))


def _rows(doc_id: str, names: LawNames, raw_markdown: str) -> dict[str, RuleRow]:
    """가리키는 조문의 번호 → 넣을 줄."""
    codes = {f"{DOC_CODE}{number}#{article}" if article else f"{DOC_CODE}{number}": f"{DOC_CODE}{number}" for number, article in names.references(body_of(raw_markdown))}
    return {code: (REFERENCES, doc_id, law, code) for code, law in codes.items()}


async def link_laws(conn, source: SourceVersion, names: LawNames, raw_markdown: str) -> int:
    """이 판의 줄을 지금 찾은 것에 맞춤. 바꾼 줄 수. A급은 만들지 않음. 부르는 쪽이 문서 행을 잠금."""
    if withheld(source.security_level):
        return 0
    found = _rows(source.doc_id, names, raw_markdown)
    stored: Mapping[str, Mapping] = {row["code"]: row for row in await conn.fetch(_LINKS_SQL, source.doc_id, source.version_id, REFERENCES)}
    gone = [row["assertion_id"] for code, row in stored.items() if row["is_active"] and code not in found]
    if gone:
        await conn.execute("UPDATE knowledge_assertion SET is_active = FALSE WHERE assertion_id = ANY($1::uuid[])", gone)
    new = [row for code, row in sorted(found.items()) if code not in stored or not (stored[code]["is_active"] or stored[code]["taken_back"])]
    if new:
        await insert_rule_rows(conn, source, new)
    return len(gone) + len(new)
