"""지식의 새벽 정리(계정 `rag_pipeline`, 법령을 받은 뒤): 답할 것이 없는 할 일 닫기 → 사규와 법령 다시 잇기 → 바뀐 법을 소관 부서장에게 묻기.

- 닫는 것: 화면에는 이미 안 보이지만 두면 작업함의 대기 수(500건 상한)에 듦. 든 문서가 A급이거나, 적힌 판이 현행도 검수 대기도 아니거나, 충돌 후보면 그새 쌍으로 등록됐거나
  함께 볼 수 있는 부서가 없어짐, "다시 확인"이면 쌍을 거둠, 추천이면 부서를 껐거나 그새 열림. 닫은 뒤 옛 판으로 되돌리면 그 판의 후보는 돌아오지 않음(다음에 올릴 때 다시 찾음).
- 다시 잇기: 올린 뒤에 들어온 법령, 이 일이 생기기 전의 문서, A급에서 내려온 문서를 따라잡음.
"""
import json
from collections.abc import Mapping
from dataclasses import dataclass

from rag_pipeline.jobs import skip_failed
from rag_pipeline.law_changes import ask_about_laws
from rag_pipeline.law_links import law_names, link_laws
from rag_pipeline.rule_rows import SourceVersion
from rag_shared.current_version import current_predicate, today_kst
from rag_shared.knowledge_tasks import CONFLICT_PAIR, DOCUMENT_DEPT, DOCUMENT_LAW, KIND_OF, registered_sql
from rag_shared.law_names import LawNames
from rag_shared.policy.protection import derivable, share_readers
from rag_shared.policy.protection_sql import derivable_sql
from rag_shared.source_check import WHOLE
from rag_shared.sql import render

CLOSED_HERE = sorted(KIND_OF.keys() - {DOCUMENT_LAW})  # 법령은 `ask_about_laws` 가 닫음
_TASKS_SQL = "SELECT task_id, target_type, target_id, payload_json::text AS payload FROM review_task WHERE task_type = ANY($1::text[]) AND target_type = ANY($2::text[]) AND status = 'pending'"
_DOCS_SQL = """
SELECT doc_id, security_level, allowed_depts, current_version_id::text AS current,
       ARRAY(SELECT version_id::text FROM document_version v WHERE v.doc_id = d.doc_id AND v.version_status = 'pending_review') AS waiting
FROM document d WHERE doc_id = ANY($1::text[])
"""
_PAIRS_SQL = """
SELECT ka.assertion_id::text AS id, ka.subject_key, ka.object_key FROM knowledge_assertion ka WHERE {registered}
"""
_CLOSE_SQL = "UPDATE review_task SET status = 'revoked', decided_at = now() WHERE task_id = ANY($1::uuid[]) AND status = 'pending' RETURNING task_id"
_CURRENT_SQL = """
SELECT d.doc_id, d.security_level, d.allowed_depts, v.version_id, v.raw_markdown FROM document d JOIN document_version v ON v.version_id = d.current_version_id
WHERE d.doc_id = {doc_id} AND {current} AND {derivable} FOR SHARE OF d
"""
_CURRENT_DOCS_SQL = """
SELECT d.doc_id FROM document d JOIN document_version v ON v.version_id = d.current_version_id WHERE {current} AND {derivable} ORDER BY d.doc_id
"""


@dataclass(frozen=True)
class Facts:
    """할 일이 아직 답할 것인지 보는 데 쓰는 지금 값."""
    docs: Mapping[str, Mapping]
    pairs: Mapping[str, frozenset[str]]  # 등록된 쌍: 줄 번호 → 두 문서
    open_depts: frozenset[str]  # 끄지 않은 부서


def _in_use(doc: Mapping, version: str | None) -> bool:
    if not derivable(doc["security_level"]):
        return False
    return doc["current"] is not None if version is None else version in (doc["current"], *doc["waiting"])


def stale(task: Mapping, facts: Facts) -> bool:
    payload = json.loads(task["payload"])
    named = [facts.docs.get(doc_id) for doc_id in payload["docs"]]
    if None in named or not all(_in_use(doc, payload["versions"].get(doc["doc_id"])) for doc in named):
        return True
    if task["target_type"] == CONFLICT_PAIR:
        return task["target_id"] not in facts.pairs
    if task["target_type"] == DOCUMENT_DEPT:
        return payload["dept"] not in facts.open_depts or not {payload["dept"], *WHOLE}.isdisjoint(named[0]["allowed_depts"])
    return frozenset(payload["docs"]) in facts.pairs.values() or not share_readers(*named)


async def _close_stale(conn) -> int:
    tasks = await conn.fetch(_TASKS_SQL, sorted(set(KIND_OF.values())), CLOSED_HERE)
    docs = await conn.fetch(_DOCS_SQL, sorted({doc for task in tasks for doc in json.loads(task["payload"])["docs"]}))
    sql, args = render(_PAIRS_SQL, registered=registered_sql("ka"))
    facts = Facts({row["doc_id"]: row for row in docs}, {row["id"]: frozenset((row["subject_key"], row["object_key"])) for row in await conn.fetch(sql, *args)},
                  frozenset(row["dept_code"] for row in await conn.fetch("SELECT dept_code FROM department WHERE is_active")))
    return len(await conn.fetch(_CLOSE_SQL, [task["task_id"] for task in tasks if stale(task, facts)]))


async def _relink_one(conn, names: LawNames, wanted: Mapping[str, object]) -> int:
    async with conn.transaction():
        sql, args = render(_CURRENT_SQL, **wanted)
        row = await conn.fetchrow(sql, *args)
        return await link_laws(conn, SourceVersion(row["doc_id"], row["version_id"], row["security_level"], row["allowed_depts"]), names, row["raw_markdown"]) if row else 0


async def _relink(conn, tally) -> int:
    """현행 문서마다 한 트랜잭션. 바뀐 줄 수."""
    names, wanted, changed = await law_names(conn), {"current": current_predicate(today_kst()), "derivable": derivable_sql()}, 0
    every, dates = render(_CURRENT_DOCS_SQL, **wanted)
    for doc_id in [row["doc_id"] for row in await conn.fetch(every, *dates)]:
        with skip_failed(conn, tally, "사규와 법령을 잇는 문서 하나를"):
            changed += await _relink_one(conn, names, {"doc_id": doc_id, **wanted})
    return changed


async def knowledge_upkeep(conn, tally) -> None:
    """`done` 은 닫은 할 일의 수."""
    tally.done = await _close_stale(conn)
    tally.more["law_links_changed"] = await _relink(conn, tally)
    tally.more["law_tasks_open"] = await ask_about_laws(conn, today_kst())
