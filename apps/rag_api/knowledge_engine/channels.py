"""채널·그래프·존재 공개 SQL. 열람 조각은 acl.py 에서 받습니다.
검색 채널은 `{where}`(acl_predicate) 안에서 상위 K 개를 뽑습니다(뽑은 뒤 거르지 않음).
값 자리 이름은 SQL 안의 글자(JSON 키 등)와 겹치지 않게 짓습니다(`render` 는 따옴표 안도 바꿈)."""
import json
from datetime import date

from rag_api.knowledge_engine.acl import Sql, render
from rag_shared.current_version import current_predicate

# 지난 실측과 같은 모양(계획 3.4 4번). `<@>` 는 BM25 의 음수라 오름차순이 잘 맞는 순서
KEYWORD_SQL = """
SELECT c.chunk_id, c.section_path, c.content, tsvector_to_array(c.tsv) AS lexemes,
       d.doc_id, d.title, v.version_id, v.doc_version, d.doc_type, d.source_tier, d.dept_owner, d.security_level, v.effective_from,
       -(tsv_to_text(c.tsv) <@> to_bm25query({q}, 'idx_chunk_bm25')) AS bm25
FROM chunk c JOIN document_version v ON v.version_id = c.version_id
              JOIN document d ON d.doc_id = v.doc_id
WHERE {where}
  AND c.tsv @@ replace(plainto_tsquery('simple', {q})::text, ' & ', ' | ')::tsquery
ORDER BY tsv_to_text(c.tsv) <@> to_bm25query({q}, 'idx_chunk_bm25')
LIMIT {k}
"""

VECTOR_SQL = """
SELECT c.chunk_id, c.section_path, c.content, tsvector_to_array(c.tsv) AS lexemes,
       d.doc_id, d.title, v.version_id, v.doc_version, d.doc_type, d.source_tier, d.dept_owner, d.security_level, v.effective_from,
       c.embedding <=> {vec}::halfvec AS distance
FROM chunk c JOIN document_version v ON v.version_id = c.version_id
              JOIN document d ON d.doc_id = v.doc_id
WHERE {where}
ORDER BY c.embedding <=> {vec}::halfvec
LIMIT {k}
"""

# 관련 법령(참고, 경계 계약 4.15): 사내 채널과 같은 모양(채널마다 정렬 상위 K, 합치기는 앱). 열람 조건 없음, `{where}` 는 law_current.
# 행 키는 사내 채널과 같은 이름(chunk_id)이라 keyword·vector 를 같이 씀
LAW_KEYWORD_SQL = """
SELECT lc.law_chunk_id AS chunk_id, lc.doc_code, lr.title, lr.law_version, lc.section_path, lc.content, lr.effective_from,
       -(tsv_to_text(lc.tsv) <@> to_bm25query({q}, 'idx_law_chunk_bm25')) AS bm25
FROM law_chunk lc JOIN law_reference lr ON lr.law_version_id = lc.law_version_id
WHERE {where}
  AND lc.tsv @@ replace(plainto_tsquery('simple', {q})::text, ' & ', ' | ')::tsquery
ORDER BY tsv_to_text(lc.tsv) <@> to_bm25query({q}, 'idx_law_chunk_bm25')
LIMIT {k}
"""

LAW_VECTOR_SQL = """
SELECT lc.law_chunk_id AS chunk_id, lc.doc_code, lr.title, lr.law_version, lc.section_path, lc.content, lr.effective_from,
       lc.embedding <=> {vec}::halfvec AS distance
FROM law_chunk lc JOIN law_reference lr ON lr.law_version_id = lc.law_version_id
WHERE {where}
ORDER BY lc.embedding <=> {vec}::halfvec
LIMIT {k}
"""


def law_current(today: date) -> Sql:
    """시행 중인 법령 판(경계 계약 4.15 판 고르기): active 이고 시행일 ≤ 오늘, 종료일이 없거나 오늘 이후."""
    return Sql("lr.status = 'active' AND lr.effective_from <= $? AND (lr.effective_to IS NULL OR lr.effective_to >= $?)",
               (today, today))


# 문서마다 대표 청크 하나: 키워드가 가장 잘 맞는 청크, 없으면 첫 청크. 결과는 doc_id 순(DISTINCT ON)
# 토큰이 하나도 맞지 않으면 `<@>` 가 0 이라 bm25 는 NULL(키워드 점수 없음)
REPRESENTATIVE_SQL = """
SELECT DISTINCT ON (d.doc_id)
       c.chunk_id, c.section_path, c.content, tsvector_to_array(c.tsv) AS lexemes,
       d.doc_id, d.title, v.version_id, v.doc_version, d.doc_type, d.source_tier, d.dept_owner, d.security_level, v.effective_from,
       NULLIF(-(tsv_to_text(c.tsv) <@> to_bm25query({q}, 'idx_chunk_bm25')), 0) AS bm25
FROM chunk c JOIN document_version v ON v.version_id = c.version_id
              JOIN document d ON d.doc_id = v.doc_id
WHERE {where} AND d.doc_id = ANY({doc_ids}::text[])
ORDER BY d.doc_id, tsv_to_text(c.tsv) <@> to_bm25query({q}, 'idx_chunk_bm25'), c.chunk_index
"""

# 존재 공개 안내: 볼 수 없는 공개 표시 문서의 ID·제목·소관 부서명만. 본문·청크는 읽지 않음
DISCOVERABLE_SQL = """
SELECT d.doc_id, d.title, d.dept_owner, dep.default_name AS dept_name
FROM document d JOIN document_version v ON v.version_id = d.current_version_id
                 JOIN department dep ON dep.dept_code = d.dept_owner
WHERE {hidden} AND d.is_discoverable
"""

# 협업 그래프 출처 문서(요청 문서·그래프 채널의 상위 문서). `{where}` 는 acl_predicate
# 고른 문서 중 볼 수 있는 현행 문서(qa 5-13). `{where}` 에 doc_id 조건까지 들어 있음
VISIBLE_DOCS_SQL = """
SELECT d.doc_id, d.security_level
FROM document d JOIN document_version v ON v.version_id = d.current_version_id
WHERE {where}
"""

# 그래프의 원천은 knowledge_assertion(경계 계약 4.9). 출처 문서가 볼 수 있는 현행 문서인 승인·활성 명제만(04 v2.1 그래프 탐색 예시와 같은 조건).
# 근거 판이 정해진 명제는 그 판이 지금 현행일 때만
GRAPH_EDGES_SQL = """
SELECT ka.relation_type, ka.subject_key, ka.object_key, ka.condition_json::text AS cond
FROM knowledge_assertion ka
JOIN document d ON d.doc_id = ka.source_doc_id
JOIN document_version v ON v.version_id = d.current_version_id
WHERE {where} AND ka.status = 'approved' AND ka.is_active
  AND ka.relation_type IN ('precedes', 'requiresForm', 'conflictsWith')
  AND (ka.evidence_version_id IS NULL OR ka.evidence_version_id = d.current_version_id)
"""
GRAPH_DOCS_SQL = """
SELECT d.doc_id, d.title
FROM document d JOIN document_version v ON v.version_id = d.current_version_id
WHERE {where} AND d.doc_id = ANY({doc_ids}::text[])
"""
MAX_GRAPH_HOPS = 5  # 앞뒤 각각(메인기획 정제 스크립트 build_pgvector_chunks.py 의 MAX_GRAPH_HOPS 와 같음)

# 그래프가 가리키는 문서. `{where}` 는 visible_predicate(현행 조건 없음): 볼 수 있는 폐기 문서도 남기고 is_active 를 다시 채움.
# `{current}` 는 현행 판 조건(종료일 지난 대상은 폐기로 보임. 포인터가 없으면 LEFT JOIN 의 NULL 이라 거짓)
GRAPH_TARGETS_SQL = """
SELECT d.doc_id, coalesce({current}, false) AS is_active, d.dept_owner, d.title
FROM document d LEFT JOIN document_version v ON v.version_id = d.current_version_id
WHERE {where} AND d.doc_id = ANY({target_ids}::text[])
"""


async def _fetch(pool, template: str, **params) -> list:
    sql, args = render(template, **params)
    return await pool.fetch(sql, *args)


async def keyword(pool, where: Sql, query: str, k: int, sql: str = KEYWORD_SQL) -> list:
    """`query` 는 토큰을 공백으로 이은 글. `sql` 은 사내(KEYWORD_SQL) 또는 법령(LAW_KEYWORD_SQL)."""
    # 같은 BM25 는 물리 순서로 나와 다시 적재하면 바뀜 → chunk_id 로 고정(SQL 에 둘째 키를 두면 BM25 인덱스 정렬을 못 탈 수 있음)
    # ponytail: LIMIT k 경계에 걸친 동점 중 무엇이 들어오는지는 여전히 물리 순서. 경계까지 고정하려면 k+여유로 받아 앱에서 자름
    return sorted(await _fetch(pool, sql, where=where, q=query, k=k), key=lambda r: (-r["bm25"], r["chunk_id"]))


async def vector(pool, where: Sql, vec: list[float], k: int, sql: str = VECTOR_SQL, ef_search: int | None = None) -> list:
    """`ef_search` 를 주면 이 트랜잭션에만 HNSW 후보 폭을 넓힘(SET LOCAL). 없으면 서버 기본(40)."""
    sql, args = render(sql, where=where, vec=str(vec), k=k)
    async with pool.acquire() as conn, conn.transaction(readonly=True):
        await conn.execute("SET LOCAL hnsw.iterative_scan = 'relaxed_order'")
        if ef_search is not None:
            await conn.execute(f"SET LOCAL hnsw.ef_search = {int(ef_search)}")  # SET 은 값 자리를 못 받아 정수로만 넣음
        rows = await conn.fetch(sql, *args)
    return sorted(rows, key=lambda r: (r["distance"], r["chunk_id"]))  # relaxed_order 는 순서가 조금 어긋날 수 있음. 동점은 chunk_id(LIMIT 경계 동점은 키워드와 같은 한계)


async def representative(pool, where: Sql, doc_ids: list[str], query: str) -> list:
    return await _fetch(pool, REPRESENTATIVE_SQL, where=where, q=query, doc_ids=doc_ids)


async def discoverable(pool, hidden: Sql) -> list:
    return await _fetch(pool, DISCOVERABLE_SQL, hidden=hidden)


async def visible_docs(pool, where: Sql) -> dict[str, str]:
    """조건에 드는 문서 ID → 등급(거부 감사의 reason 에 씀)."""
    return {r["doc_id"]: r["security_level"] for r in await _fetch(pool, VISIBLE_DOCS_SQL, where=where)}


def _hops(start: str, adj: dict[str, list[str]]) -> list[tuple[int, str]]:
    """넓이 우선, MAX_GRAPH_HOPS 까지, 이미 본 문서는 다시 가지 않음(순환 안전)."""
    seen, frontier, out = {start}, [(0, start)], []
    for dist, node in frontier:
        if dist < MAX_GRAPH_HOPS:
            for nxt in adj.get(node, []):
                if nxt not in seen:
                    seen.add(nxt)
                    out.append((dist + 1, nxt))
                    frontier.append((dist + 1, nxt))
    return out


def build_graph_meta(doc_id: str, title: str, edges: list[dict]) -> dict | None:
    """명제 → 협업 그래프 메타(옛 ontology_graph_meta 모양). 메인기획 정제 스크립트의 precompile_ontology_graph_meta 와 같은
    규칙: precedes 를 양방향으로 MAX_GRAPH_HOPS 까지, 앞 단계 번호는 가장 먼 앞 거리 기준, 흐름 이름은 "제목 연계 절차".
    단계의 제목·소관 부서·현행 여부는 filter_graph 가 볼 수 있는 문서에서 채움. 단계도 충돌도 없으면 None(그래프 없음)."""
    prev_adj: dict[str, list[str]] = {}
    next_adj: dict[str, list[str]] = {}
    forms: dict[str, str] = {}
    conflicts = []
    for e in sorted(edges, key=lambda e: (e["relation_type"], e["subject_key"], e["object_key"])):
        s, o = e["subject_key"], e["object_key"]
        if e["relation_type"] == "precedes":
            next_adj.setdefault(s, []).append(o)
            prev_adj.setdefault(o, []).append(s)
        elif e["relation_type"] == "requiresForm":
            forms.setdefault(s, o)
        elif e["relation_type"] == "conflictsWith" and s == doc_id:
            cond = json.loads(e["cond"] or "{}")
            conflicts.append({"target_doc_id": o, "clause_pair": cond.get("clause_pair", ""),
                              "priority_rule": cond.get("priority_rule", "")})
    prev, nxt = _hops(doc_id, prev_adj), _hops(doc_id, next_adj)
    if not prev and not nxt and not conflicts:
        return None
    far = max((d for d, _ in prev), default=0)
    step = lambda n, d: {"step": n, "doc_id": d, **({"required_form_id": forms[d]} if d in forms else {})}  # noqa: E731
    return {"workflow_name": f"{title} 연계 절차" if prev or nxt else "", "current_step": far + 1,
            "prev_steps": [step(far - d + 1, x) for d, x in sorted(prev, key=lambda h: (-h[0], h[1]))],
            "next_steps": [step(far + 1 + d, x) for d, x in sorted(nxt, key=lambda h: (h[0], h[1]))],
            "conflicts": conflicts}


async def graph_meta(pool, where: Sql, doc_ids: list[str]) -> dict[str, dict]:
    """문서 ID → 협업 그래프 메타(볼 수 있는 현행 문서만, 그래프가 있는 것만).
    ponytail: 볼 수 있는 명제를 전부 읽어 앱에서 훑음(명제 수천 개까지). 커지면 시작 문서에서 재귀 CTE(04 v2.1 그래프 탐색 예시)로"""
    docs = await _fetch(pool, GRAPH_DOCS_SQL, where=where, doc_ids=doc_ids)
    if not docs:
        return {}
    edges = [dict(r) for r in await _fetch(pool, GRAPH_EDGES_SQL, where=where)]
    metas = {r["doc_id"]: build_graph_meta(r["doc_id"], r["title"], edges) for r in docs}
    return {d: m for d, m in metas.items() if m}


async def graph_targets(pool, visible: Sql, target_ids: list[str], today: date
                        ) -> tuple[dict[str, bool], dict[str, str], dict[str, str]]:
    """볼 수 있는 문서만: (문서 ID → 현행 포인터가 active 버전을 가리키는지, 문서 ID → 소관 부서, 문서 ID → 제목).
    볼 수 없거나 없는 문서는 빠짐."""
    rows = await _fetch(pool, GRAPH_TARGETS_SQL, current=current_predicate(today), where=visible, target_ids=target_ids)
    return ({r["doc_id"]: r["is_active"] for r in rows}, {r["doc_id"]: r["dept_owner"] for r in rows},
            {r["doc_id"]: r["title"] for r in rows})
