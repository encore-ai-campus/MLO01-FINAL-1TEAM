"""더는 답할 것이 없는 지식의 할 일 닫기(계정 `rag_pipeline`). 화면에는 이미 안 보이지만 두면 작업함의 대기 수(500건 상한)에 듦.

닫는 것: 든 문서가 A급이거나, 적힌 판이 현행도 검수 대기도 아니거나, 충돌 후보면 그새 쌍으로 등록됐거나 함께 볼 수 있는 부서가 없어짐, "다시 확인"이면 쌍을 거둠.
닫은 뒤 옛 판으로 되돌리면 그 판의 후보는 돌아오지 않음(다음에 올릴 때 다시 찾음).
"""
import json
from collections.abc import Mapping

from rag_shared.knowledge_tasks import CONFLICT_PAIR, KIND, VERSION_PAIR, registered_sql
from rag_shared.policy.protection import derivable, share_readers
from rag_shared.sql import render

_TASKS_SQL = "SELECT task_id, target_type, target_id, payload_json::text AS payload FROM review_task WHERE task_type = $1 AND target_type = ANY($2::text[]) AND status = 'pending'"
_DOCS_SQL = """
SELECT doc_id, security_level, allowed_depts, current_version_id::text AS current,
       ARRAY(SELECT version_id::text FROM document_version v WHERE v.doc_id = d.doc_id AND v.version_status = 'pending_review') AS waiting
FROM document d WHERE doc_id = ANY($1::text[])
"""
_PAIRS_SQL = """
SELECT ka.assertion_id::text AS id, ka.subject_key, ka.object_key FROM knowledge_assertion ka WHERE {registered}
"""
_CLOSE_SQL = "UPDATE review_task SET status = 'revoked', decided_at = now() WHERE task_id = ANY($1::uuid[]) AND status = 'pending' RETURNING task_id"


def _in_use(doc: Mapping, version: str | None) -> bool:
    if not derivable(doc["security_level"]):
        return False
    return doc["current"] is not None if version is None else version in (doc["current"], *doc["waiting"])


def stale(task: Mapping, docs: Mapping[str, Mapping], pairs: Mapping[str, frozenset[str]]) -> bool:
    payload = json.loads(task["payload"])
    named = [docs.get(doc_id) for doc_id in payload["docs"]]
    if None in named or not all(_in_use(doc, payload["versions"].get(doc["doc_id"])) for doc in named):
        return True
    if task["target_type"] == CONFLICT_PAIR:
        return task["target_id"] not in pairs
    return frozenset(payload["docs"]) in pairs.values() or not share_readers(*named)


async def knowledge_upkeep(conn, tally) -> None:
    tasks = await conn.fetch(_TASKS_SQL, KIND, [VERSION_PAIR, CONFLICT_PAIR])
    docs = {row["doc_id"]: row for row in await conn.fetch(_DOCS_SQL, sorted({doc for task in tasks for doc in json.loads(task["payload"])["docs"]}))}
    sql, args = render(_PAIRS_SQL, registered=registered_sql("ka"))
    pairs = {row["id"]: frozenset((row["subject_key"], row["object_key"])) for row in await conn.fetch(sql, *args)}
    tally.done = len(await conn.fetch(_CLOSE_SQL, [task["task_id"] for task in tasks if stale(task, docs, pairs)]))
