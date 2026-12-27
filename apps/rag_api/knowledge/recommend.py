"""부서의 목적과 핵심 용어에 맞는 문서를 그 문서의 소관 부서장과 관리자에게 추천(서비스 기획서 v2.0 54줄, 시나리오 v2.5 150줄). 모델을 부르지 않음.

- 대상: 현행이고 부서 한정(A급이 아님)이고 아직 이 부서에 열리지 않은 문서. 모두가 보는 문서는 소관 부서장이 정할 것이 없음.
- 핵심 용어가 붙은 문서가 먼저(맞은 용어가 많은 순), 그다음 목적의 글로 키워드 검색한 순. 목적의 낱말을 회사가 정한 몫(`recommend_overlap_min`)보다 적게 담은 문서는 뺌:
  흔한 낱말 하나만 같아도 검색에는 나옴.
- 만든 사람에게는 몇 건이 올라갔는지도 알리지 않음: 볼 수 없는 문서의 수가 됨.
- 사람이 답한 문서 · 부서는 다시 올리지 않음.
- shortcut: 부서를 만든 뒤에 올라온 문서는 추천하지 않음, 목적이나 핵심 용어를 다시 바꾸면 그때 함께 찾음.
"""
from rag_api.knowledge_engine import term_stats
from rag_api.knowledge_engine.pg_backend import KEYWORD_SQL
from rag_shared.current_version import current_predicate, today_kst
from rag_shared.knowledge_tasks import DEPT_KIND, DOCUMENT_DEPT, replace_tasks
from rag_shared.policy.protection_sql import derivable_sql, open_to_sql
from rag_shared.policy_settings.ontology_policy import OntologyPolicy
from rag_shared.sql import Sql, render
from rag_shared.tokenize import tokenize_ko

CHUNKS_PER_DOCUMENT = 10  # 키워드 검색은 조각을 찾으므로 문서 수보다 넉넉히
FOCUS_DOCS_SQL = """
SELECT d.doc_id, m.concepts
FROM document d JOIN document_version v ON v.version_id = d.current_version_id
CROSS JOIN LATERAL (
    SELECT array_agg(o.concept_id ORDER BY o.concept_id) AS concepts FROM ontology_concept o
    WHERE o.concept_id = ANY({focus}::text[]) AND o.status = 'approved' AND o.is_active
      AND (d.doc_id = ANY(o.related_doc_ids) OR EXISTS (SELECT FROM chunk c WHERE c.version_id = v.version_id AND o.concept_id = ANY(c.concept_ids)))) m
WHERE {where} AND m.concepts IS NOT NULL
ORDER BY cardinality(m.concepts) DESC, d.doc_id LIMIT {limit}
"""
LEXEMES_SQL = """
SELECT c.chunk_id, tsvector_to_array(c.tsv) AS lexemes
FROM chunk c JOIN document_version v ON v.version_id = c.version_id JOIN document d ON d.current_version_id = v.version_id
WHERE {where} AND c.chunk_id = ANY({chunks})
"""
OWNERS_SQL = "SELECT doc_id, dept_owner FROM document WHERE doc_id = ANY($1::text[])"
_DECIDED = f"""NOT EXISTS (SELECT FROM review_task t WHERE t.task_type = '{DEPT_KIND}' AND t.target_type = '{DOCUMENT_DEPT}' AND t.target_id = d.doc_id || ' ' || $?
                           AND t.status IN ('approved', 'rejected'))"""


async def _by_mission(conn, mission: str | None, where: Sql, policy: OntologyPolicy) -> list[str]:
    """한 조각이 목적의 낱말을 정한 몫 이상 담은 문서. 몫은 근거 부족 판정과 같은 셈(드문 낱말일수록 무거움)."""
    words = tokenize_ko(mission or "")
    if not words:
        return []
    sql, args = render(KEYWORD_SQL, where=where, q=" ".join(words), k=policy.recommend_documents_max * CHUNKS_PER_DOCUMENT)
    found, stats = await conn.fetch(sql, *args), term_stats.current()
    sql, args = render(LEXEMES_SQL, where=where, chunks=[row["chunk_id"] for row in found])
    lexemes = dict(await conn.fetch(sql, *args))
    return list(dict.fromkeys(row["doc_id"] for row in found if stats.coverage(words, lexemes[row["chunk_id"]]) >= policy.recommend_overlap_min))


async def _found(conn, dept_code: str, policy: OntologyPolicy) -> dict[str, list[str]]:
    """추천할 문서 → 맞은 핵심 용어(목적의 글로 찾은 것은 빈 목록)."""
    dept = await conn.fetchrow("SELECT mission_profile, focus_concept_ids, is_active FROM department WHERE dept_code = $1", dept_code)
    if not dept["is_active"]:
        return {}
    closed = Sql(" AND NOT ") + open_to_sql(dept_code) + Sql(" AND ")
    where = current_predicate(today_kst()) + Sql(" AND ") + derivable_sql() + closed + Sql(_DECIDED, (dept_code,))
    sql, args = render(FOCUS_DOCS_SQL, focus=dept["focus_concept_ids"], where=where, limit=policy.recommend_documents_max)
    found = {row["doc_id"]: row["concepts"] for row in await conn.fetch(sql, *args)}
    rest = where + Sql(" AND NOT d.doc_id = ANY($?::text[])", (list(found),))
    return found | {doc: [] for doc in (await _by_mission(conn, dept["mission_profile"], rest, policy))[:policy.recommend_documents_max - len(found)]}


async def recommend(conn, dept_code: str, policy: OntologyPolicy) -> None:
    """이 부서의 추천을 지금의 목적 · 핵심 용어로 다시 만듦. 부서의 행을 잠근 트랜잭션 안에서 부름. 끈 부서면 답 안 한 것을 모두 닫음."""
    found = await _found(conn, dept_code, policy)
    owners = {row["doc_id"]: row["dept_owner"] for row in await conn.fetch(OWNERS_SQL, list(found))}
    await replace_tasks(conn, DOCUMENT_DEPT, [
        (f"{doc} {dept_code}", owners[doc], "focus" if concepts else "mission", {"docs": [doc], "versions": {}, "dept": dept_code, "concepts": concepts})
        for doc, concepts in found.items()], dept=dept_code)
