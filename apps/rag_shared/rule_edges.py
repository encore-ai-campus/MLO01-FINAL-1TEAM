"""실시간 규칙 엣지(경계 계약 4.9): 판 머리말의 `step_prev`·`step_next`·`required_form_id` → `knowledge_assertion` 명제.

게시 함수(파이프라인)와 개발 DB 적재가 같은 함수를 씁니다. 충돌 쌍(`conflictsWith`)은 머리말이 아니라 관리 화면의 등록에서 옵니다(개발 DB 적재만 파일에서).
서버의 그래프 채널은 이 명제를 양방향으로 훑어 협업 그래프를 만듭니다(knowledge_engine/engine.py `build_graph_meta`).
"""
from collections.abc import Mapping
from typing import Any, NamedTuple


class Edge(NamedTuple):
    relation_type: str  # ontology_relation_type(init_v2.1.sql): precedes | requiresForm | conflictsWith
    subject_key: str
    object_key: str


def rule_edges(meta: Mapping[str, Any]) -> list[Edge]:
    """그 판이 출처인 엣지. 앞 단계 → 이 문서, 이 문서 → 뒤 단계, 이 문서 → 필수 양식. 같은 엣지는 한 번만."""
    doc = meta["doc_id"]
    edges = [*(Edge("precedes", p, doc) for p in meta.get("step_prev") or []),
             *(Edge("precedes", doc, n) for n in meta.get("step_next") or [])]
    if meta.get("required_form_id"):
        edges.append(Edge("requiresForm", doc, meta["required_form_id"]))
    return list(dict.fromkeys(e for e in edges if e.subject_key != e.object_key))
