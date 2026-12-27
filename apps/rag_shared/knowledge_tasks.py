"""지식의 할 일(`review_task`): 올릴 때 찾은 충돌 후보(`version_pair`), 등록한 쌍의 다시 확인(`conflict_pair`), 부서에 추천할 문서(`document_dept`), 바뀐 법을 가리키는 사규(`document_law`). APP 과 PIPE 가 같이 씀.

내용(`payload_json`)은 두 문서의 번호 `docs`, 찾은 때의 판 `versions`(문서 → 판. 다시 확인은 새 판이 나온 쪽만), 후보면 `found`, 추천이면 `dept` 와 맞은 용어 `concepts`, 법령이면 `law` · `law_version_id` · `effective_from` · 바뀐 조문 `articles`. 문서의 글 · 제목은 넣지 않는다:
볼 때 문서에서 읽으므로 A급이 되거나 글이 지워져도 할 일에 옛 글이 남지 않는다. 판이 지금 현행이 아닌 할 일은 보이지 않고 새벽 작업이 닫는다.
부르는 쪽이 문서 행을 잠근 트랜잭션 안에서 부른다(차례: 문서 → 할 일).
"""
import json
from collections.abc import Collection
from uuid import UUID

from rag_shared.policy.protection_sql import derivable_sql
from rag_shared.review_tasks import REVOKED, Decision
from rag_shared.sql import Sql, render

KIND, DEPT_KIND, LAW_KIND = "knowledge_candidate", "dept_recommend", "law_impact"  # review_task.task_type
VERSION_PAIR, CONFLICT_PAIR, DOCUMENT_DEPT, DOCUMENT_LAW = "version_pair", "conflict_pair", "document_dept", "document_law"  # review_task.target_type
KIND_OF = {VERSION_PAIR: KIND, CONFLICT_PAIR: KIND, DOCUMENT_DEPT: DEPT_KIND, DOCUMENT_LAW: LAW_KIND}
ASKED_ONCE = {DOCUMENT_DEPT, DOCUMENT_LAW}  # 사람이 답하면 끝. 충돌은 판이 바뀌면 다시 물음


def pair_row_sql(ka: str) -> Sql:
    """충돌 쌍의 한 줄(거둔 것도). `ka` 는 `knowledge_assertion` 의 별칭."""
    return Sql(f"{ka}.relation_type = 'conflictsWith' AND {ka}.source_type = 'manual'")


def registered_sql(ka: str) -> Sql:
    """등록되어 있는 쌍의 한 줄. A급이라 꺼져 있을 수도 있음."""
    return pair_row_sql(ka) + Sql(f" AND {ka}.status = 'approved'")


# 등록한 쌍의 번호는 문서 번호가 앞인(파이썬의 `min` 과 같은 차례) 줄의 번호
REGISTERED_PAIRS_SQL = """
SELECT CASE WHEN own.subject_key COLLATE "C" < own.object_key COLLATE "C" THEN own.assertion_id ELSE other.assertion_id END::text AS pair_id,
       own.object_key AS other_id, d.dept_owner, d.current_version_id, own.is_active AND other.is_active AS is_on
FROM knowledge_assertion own
JOIN knowledge_assertion other ON other.subject_key = own.object_key AND other.object_key = own.subject_key AND {other}
JOIN document d ON d.doc_id = own.subject_key AND d.current_version_id IS NOT NULL AND {derivable}
JOIN document o ON o.doc_id = own.object_key AND o.current_version_id IS NOT NULL AND {other_derivable}
WHERE own.subject_key = {doc_id} AND {own}
"""
_CLOSE_SQL = f"""
UPDATE review_task t SET status = $1, decided_by = $2, decision_note = $3, decided_at = now()
WHERE t.task_type = '{KIND}' AND t.status = 'pending' AND
"""
_OPEN_SQL = """
INSERT INTO review_task (task_type, target_type, target_id, target_dept_owner, reason, payload_json) SELECT $1::text, $2::text, $3::text, $4, $5, $6::jsonb
WHERE NOT $7::boolean OR NOT EXISTS (SELECT FROM review_task t WHERE t.task_type = $1 AND t.target_type = $2 AND t.target_id = $3 AND t.status IN ('approved', 'rejected'))
ON CONFLICT (task_type, target_type, target_id) WHERE status = 'pending' DO NOTHING
"""
# 답하는 중인 사람을 기다림: 그 뒤의 문장부터 그 답이 보임
_LOCK_SQL = "SELECT FROM review_task WHERE task_type = $1 AND target_type = $2 AND status = 'pending' ORDER BY task_id FOR UPDATE"
_CLOSE_OTHERS_SQL = """
UPDATE review_task t SET status = 'revoked', decided_at = now()
WHERE t.task_type = $1 AND t.target_type = $2 AND t.status = 'pending' AND ($5::text IS NULL OR t.payload_json ->> 'dept' = $5)
  AND NOT EXISTS (SELECT FROM unnest($3::text[], $4::jsonb[]) AS k(target_id, payload) WHERE k.target_id = t.target_id AND k.payload = t.payload_json)
"""


async def open_tasks(conn, target_type: str, rows: list[tuple[str, str, str, dict]]) -> None:
    """`rows` 는 (대상 번호, 소관 부서, 까닭, 내용). 같은 대상의 할 일이 이미 열려 있으면 그대로 두고, 한 번만 묻는 종류는 답한 것을 다시 열지 않음."""
    await conn.executemany(_OPEN_SQL, [(KIND_OF[target_type], target_type, target_id, dept, reason, json.dumps(payload, ensure_ascii=False), target_type in ASKED_ONCE)
                                       for target_id, dept, reason, payload in rows])


async def replace_tasks(conn, target_type: str, rows: list[tuple[str, str, str, dict]], *, dept: str | None = None) -> None:
    """이 종류의 답 안 한 할 일을 이것으로 바꿈: 여기에 없거나 내용이 달라진 것은 닫고, 없는 것만 엶. 비면 모두 닫음. `dept` 는 이 부서에 추천한 것만."""
    await conn.execute(_LOCK_SQL, KIND_OF[target_type], target_type)
    await conn.execute(_CLOSE_OTHERS_SQL, KIND_OF[target_type], target_type, [row[0] for row in rows], [json.dumps(row[3], ensure_ascii=False) for row in rows], dept)
    await open_tasks(conn, target_type, rows)


async def close_rechecks(conn, pair_ids: list[str], decision: Decision = REVOKED, note: str | None = None) -> bool:
    """닫은 것이 있는지. `note` 는 감사가 남지 않는 답일 때만: 감사가 있으면 까닭은 그 한 줄에."""
    closed = await conn.execute(_CLOSE_SQL + f"t.target_type = '{CONFLICT_PAIR}' AND t.target_id = ANY($4::text[])", *decision, note, pair_ids)
    return closed != "UPDATE 0"


async def close_candidates_between(conn, doc_ids: list[str], decision: Decision = REVOKED, *, but: UUID | None = None) -> None:
    """두 문서 사이의 답 안 한 후보를 모두 닫음(`but` 은 지금 답하는 것)."""
    await conn.execute(_CLOSE_SQL + f"t.target_type = '{VERSION_PAIR}' AND t.payload_json -> 'docs' @> to_jsonb($4::text[]) AND t.task_id IS DISTINCT FROM $5",
                       *decision, None, doc_ids, but)


async def open_rechecks(conn, doc_id: str, *, only: Collection[str] | None = None, reason: str = "new_version") -> int:
    """이 문서가 든 등록된 쌍마다 "다시 확인"을 하나 엶. 앞의 것이 답 없이 남아 있으면 닫고 새 판으로 다시 엶: 그대로 두면 옛 판이 적힌 할 일이라 보이지 않음.
    상대가 현행이 아니거나 A급이면 열지 않음(돌아올 때 그 문서가 엶). `only` 는 이 상대들과의 쌍만."""
    sql, args = render(REGISTERED_PAIRS_SQL, doc_id=doc_id, own=registered_sql("own"), other=registered_sql("other"), derivable=derivable_sql(), other_derivable=derivable_sql("o"))
    found = [row for row in await conn.fetch(sql, *args) if only is None or row["other_id"] in only]
    if found:
        await close_rechecks(conn, [row["pair_id"] for row in found])
        await open_tasks(conn, CONFLICT_PAIR, [
            (row["pair_id"], row["dept_owner"], reason if row["is_on"] else "turned_off",
             {"docs": sorted((doc_id, row["other_id"])), "versions": {doc_id: str(row["current_version_id"])}}) for row in found])
    return len(found)
