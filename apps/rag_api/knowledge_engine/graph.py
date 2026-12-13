"""협업 그래프 메타 조립 · 열람 필터링 순수 로직(설계 §5)."""
from collections.abc import Sequence
import json

from rag_api.knowledge_engine.ports import GraphEdge

MAX_GRAPH_HOPS = 5  # 앞뒤 각각(메인기획 정제 스크립트 build_pgvector_chunks.py 의 MAX_GRAPH_HOPS 와 같음)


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


def build_graph_meta(doc_id: str, title: str, edges: Sequence[GraphEdge]) -> dict | None:
    """명제 → 협업 그래프 메타(옛 ontology_graph_meta 모양). 메인기획 정제 스크립트의 precompile_ontology_graph_meta 와 같은
    규칙: precedes 를 양방향으로 MAX_GRAPH_HOPS 까지, 앞 단계 번호는 가장 먼 앞 거리 기준, 흐름 이름은 "제목 연계 절차".
    단계의 제목·소관 부서·현행 여부는 filter_graph 가 볼 수 있는 문서에서 채움. 단계도 충돌도 없으면 None(그래프 없음)."""
    prev_adj: dict[str, list[str]] = {}
    next_adj: dict[str, list[str]] = {}
    forms: dict[str, str] = {}
    conflicts = []
    for e in sorted(edges, key=lambda e: (e.relation_type, e.subject_key, e.object_key)):
        s, o = e.subject_key, e.object_key
        if e.relation_type == "precedes":
            next_adj.setdefault(s, []).append(o)
            prev_adj.setdefault(o, []).append(s)
        elif e.relation_type == "requiresForm":
            forms.setdefault(s, o)
        elif e.relation_type == "conflictsWith" and s == doc_id:
            cond = json.loads(e.cond or "{}")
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


def filter_graph(source_doc_id: str, meta: dict, visible: dict[str, bool], owners: dict[str, str],
                 titles: dict[str, str]) -> dict:
    """`visible`(볼 수 있는 문서 → 현행 여부)으로 그래프를 거릅니다(설계 §5). 항목마다 source_doc_id 를 더하고
    단계에는 제목·소관 부서(`titles`·`owners`, dept_code), 충돌에는 상대 제목과 상대의 소관 부서(target_dept_owner,
    qa R2 기준 부서 판정, 응답에는 안 냄)를 더합니다. 그 밖의 필드는 그대로입니다.
    - 단계: 볼 수 없는 문서는 뺌. 볼 수 있는 폐기 문서는 남기고 is_active 를 다시 채움.
    - 서식(required_form_id)·충돌: 가리키는 문서가 볼 수 있는 현행일 때만 남김(서식은 키만 뺌).
      둘 다 is_active 가 없어 폐기 문서가 표시 없이 열리거나 병기되기 때문"""
    out = dict(meta)
    for key in ("prev_steps", "next_steps"):
        if key in meta:
            out[key] = [{**{k: v for k, v in s.items() if k != "required_form_id" or visible.get(v) is True},
                         "title": titles[s["doc_id"]], "dept_code": owners[s["doc_id"]],
                         "is_active": visible[s["doc_id"]], "source_doc_id": source_doc_id}
                        for s in meta[key] if s.get("doc_id") in visible]
    if "conflicts" in meta:
        out["conflicts"] = [{**c, "target_title": titles[c["target_doc_id"]], "source_doc_id": source_doc_id,
                             "target_dept_owner": owners[c["target_doc_id"]]}
                            for c in meta["conflicts"] if visible.get(c.get("target_doc_id")) is True]
    return out


def _steps(meta: dict) -> list[dict]:
    return [s for key in ("prev_steps", "next_steps") for s in meta.get(key, [])]


def _step_doc_ids(meta: dict) -> list[str]:
    return [s["doc_id"] for s in _steps(meta) if s.get("doc_id")]


def _referenced_ids(meta: dict) -> set[str]:
    """그래프가 가리키는 모든 문서: 단계·서식·충돌 상대."""
    ids = [*(s.get("doc_id") for s in _steps(meta)), *(s.get("required_form_id") for s in _steps(meta)),
           *(c.get("target_doc_id") for c in meta.get("conflicts", []))]
    return {i for i in ids if i}
