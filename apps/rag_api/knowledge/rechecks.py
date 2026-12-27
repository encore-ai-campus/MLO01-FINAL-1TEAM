"""문서의 등급 · 열람 부서 · 소관을 바꾼 뒤, 등록된 충돌 쌍을 담당자에게 다시 물을지. 바꾸는 트랜잭션 안에서 부름."""
import json
from collections.abc import Mapping
from typing import Any

from rag_api.knowledge_engine.conflict_priority import Pair, Side, rule_on
from rag_shared.knowledge_tasks import open_rechecks
from rag_shared.policy.protection import withheld
from rag_shared.policy_settings.document_conflicts import Priority

PRIORITY_PAIRS_SQL = """
SELECT own.condition_json::text AS terms, o.doc_id, o.title, o.dept_owner, o.security_level, o.allowed_depts
FROM knowledge_assertion own JOIN document o ON o.doc_id = own.object_key
WHERE own.subject_key = $1 AND own.relation_type = 'conflictsWith' AND own.source_type = 'manual' AND own.status = 'approved'
"""


def _side(doc: Mapping[str, Any]) -> Side:
    return Side(doc["doc_id"], doc["title"], doc["dept_owner"], doc["security_level"], tuple(doc["allowed_depts"]))


async def ask_again(conn, before: Mapping[str, Any], after: Mapping[str, Any], default: Priority) -> None:
    """A급에서 내려오면 모두(A급인 동안 꺼진 쌍은 저절로 켜지지 않음). 그 밖에는 우선하는 쪽이 달라진 쌍만(원문 없음: 말없이 뒤집히지 않게)."""
    now_level = after.get("security_level", before["security_level"])
    if withheld(now_level):  # 쌍이 꺼지고, 지식에 쓰지 않음
        return
    if withheld(before["security_level"]):
        await open_rechecks(conn, before["doc_id"])
        return
    turned = set()
    for row in await conn.fetch(PRIORITY_PAIRS_SQL, before["doc_id"]):
        terms = json.loads(row["terms"])
        was, now = (rule_on(Pair((_side(doc), _side(row)), priority=terms.get("priority"), priority_doc_id=terms.get("priority_doc_id")), default)
                    for doc in (before, {**before, **after}))
        if was != now:
            turned.add(row["doc_id"])
    if turned:
        await open_rechecks(conn, before["doc_id"], only=turned, reason="priority_changed")
