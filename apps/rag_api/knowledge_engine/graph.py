"""협업 그래프 메타 조립 · 열람 필터링 · Step-wise 관계별 경로 탐색 엔진(설계 §5, 계획 2.3절)."""
from collections.abc import Mapping, Sequence
import json
from uuid import UUID

from rag_api.knowledge_engine.acl import AccessFilter
from rag_api.knowledge_engine.conflict_priority import Pair, Side, split_clauses
from rag_api.knowledge_engine.ports import Direction, GraphEdge, GraphStore, RelationType
from rag_api.knowledge_engine.types import GraphBudget, GraphDoc


def _hops(
    start: str,
    adj: dict[str, list[str]],
    max_hops: int,
    blocked_intermediates: set[str] | frozenset[str] | None = None,
) -> list[tuple[int, str]]:
    """넓이 우선, max_hops 까지, 이미 본 문서는 다시 가지 않음(순환 안전).
    `blocked_intermediates` 정점은 리프(폐기 문서 `is_active=False` 표시 유지)까지만 기록하고
    다음 홉 프런티어로는 확장하지 않습니다(P1-1 경로 단위 ACL 재연결 차단)."""
    seen, frontier, out = {start}, [(0, start)], []
    for dist, node in frontier:
        if dist < max_hops:
            for nxt in adj.get(node, []):
                if nxt not in seen:
                    seen.add(nxt)
                    out.append((dist + 1, nxt))
                    if not blocked_intermediates or nxt not in blocked_intermediates:
                        frontier.append((dist + 1, nxt))
    return out


def _interleave_by_origin(edges: list[GraphEdge], frontier: list[str], *, direction: Direction) -> list[GraphEdge]:
    """프런티어(씨앗)별 라운드로빈 정렬: 앞 씨앗이 뒤 씨앗의 1-hop 이웃·프런티어 슬롯을 굶기지 않게."""
    grouped: dict[str, list[GraphEdge]] = {node: [] for node in frontier}
    for edge in edges:
        origin = edge.subject_key if direction == "out" else edge.object_key
        if origin in grouped:
            grouped[origin].append(edge)
    out: list[GraphEdge] = []
    idx = 0
    while True:
        progressed = False
        for node in frontier:
            bucket = grouped[node]
            if idx < len(bucket):
                out.append(bucket[idx])
                progressed = True
        if not progressed:
            break
        idx += 1
    return out


async def _verify_step(
    store,
    flt: AccessFilter,
    raw_edges: Sequence[GraphEdge],
    *,
    relation_type: RelationType,
    direction: Direction,
    frontier_set: set[str],
) -> list[GraphEdge]:
    """후보 간선의 `assertion_id` 를 PG 원본에서 직접 검증하고 권위 필드만 채택합니다(P0-3)."""
    ids = [e.assertion_id for e in raw_edges if e.assertion_id is not None]
    if not ids:
        return []
    verified = await store.verify_assertions(flt, ids)
    out: list[GraphEdge] = []
    seen_ids: set[UUID] = set()
    for raw in raw_edges:
        aid = raw.assertion_id
        if aid is None or aid in seen_ids:
            continue
        edge = verified.get(aid)
        if edge is None or edge.relation_type != relation_type:
            continue
        origin = edge.subject_key if direction == "out" else edge.object_key
        if origin not in frontier_set:
            continue
        seen_ids.add(aid)
        out.append(edge)
    return out


async def collect_graph_edges(
    graph: GraphStore,
    store,
    flt: AccessFilter,
    seeds: Sequence[str],
    budget: GraphBudget,
) -> tuple[list[GraphEdge], frozenset[str]]:
    """관계별 Step-wise 그래프 탐색(계획 2.3절).

    1단계: 씨앗 집합만 대상으로 `conflictsWith` 1-hop(`out`) 직접 조회·검증(연쇄 다중 홉 금지).
           고팬아웃 `precedes` 가 `max_edges` 를 소진해도 컴플라이언스 충돌 경고가 무음 생략되지 않도록 우선 확보합니다.
           충돌 쌍은 두 문서에 한 줄씩 양방향으로 저장하므로(`knowledge/pairs.py`) `direction='out'` 으로 충분합니다.
    2단계: `precedes` 를 방향별(`out` · `in`)로 최대 `budget.max_hops` 까지 1-hop 씩 탐색·PG 원본 검증.
           현행 + `AuthorizationScope` 통과 정점만 다음 Hop 프런티어로 승격하고(25차 63줄 "전원 통과 강제"),
           차단된 정점 집합(`blocked_nodes`)을 함께 반환해 `build_graph_meta` 의 다중 씨앗·양방향 재연결을 막습니다.
    3단계: 수집된 절차 단계 정점 집합을 대상으로 `requiresForm` 1-hop(`out`) 단 1회 조회·검증.
    """
    seed_list = list(dict.fromkeys(seeds))
    if not seed_list or budget.max_edges <= 0:
        return [], frozenset()

    collected: dict[UUID, GraphEdge] = {}
    blocked_nodes: set[str] = set()
    step_nodes: list[str] = list(seed_list)
    step_node_set: set[str] = set(seed_list)
    # 씨앗당 max_visited_vertices 균등 할당(전체 탐색량은 max_edges · frontier_limit · statement_timeout 으로 전역 제한)
    visited_cap = budget.max_visited_vertices * len(seed_list)
    chunk_size = max(1, budget.frontier_limit)

    # 1단계: CONFLICTS_WITH 1-hop(out) 직접 조회 전용(씨앗 문서만, 연쇄 다중 홉 금지)
    raw_conflicts = await graph.step_edges(
        flt, seed_list, relation_type="conflictsWith", direction="out", limit=budget.max_edges
    )
    for edge in await _verify_step(
        store, flt, raw_conflicts, relation_type="conflictsWith", direction="out", frontier_set=set(seed_list)
    ):
        if edge.assertion_id is not None and (edge.assertion_id in collected or len(collected) < budget.max_edges):
            collected[edge.assertion_id] = edge

    # 2단계: PRECEDES 방향별 분리(out=next_steps, in=prev_steps)
    for direction in ("out", "in"):
        frontier: list[str] = list(seed_list)
        seen: set[str] = set(seed_list)
        for hop in range(1, budget.max_hops + 1):
            remaining_edges = budget.max_edges - len(collected)
            if not frontier or remaining_edges <= 0:
                break
            query_frontier = frontier if hop == 1 else frontier[: budget.frontier_limit]
            raw_edges: list[GraphEdge] = []
            for i in range(0, len(query_frontier), chunk_size):
                batch_nodes = query_frontier[i : i + chunk_size]
                rem = budget.max_edges - len(collected) - len(raw_edges)
                if rem <= 0:
                    break
                fetched = await graph.step_edges(
                    flt, batch_nodes, relation_type="precedes", direction=direction, limit=rem
                )
                raw_edges.extend(fetched)
                # 다중 씨앗 Hop 1 에서 앞 씨앗 팬아웃으로 LIMIT 에 잘려 뒤 씨앗이 0건이 된 경우 굶주림 방지 보충
                if hop == 1 and len(batch_nodes) > 1 and len(fetched) == rem:
                    hit_origins = {e.subject_key if direction == "out" else e.object_key for e in fetched}
                    starved = [n for n in batch_nodes if n not in hit_origins]
                    if starved:
                        raw_edges.extend(
                            await graph.step_edges(
                                flt, starved, relation_type="precedes", direction=direction, limit=rem
                            )
                        )
            verified = await _verify_step(
                store, flt, raw_edges, relation_type="precedes", direction=direction, frontier_set=set(query_frontier)
            )
            if not verified:
                break
            ordered = _interleave_by_origin(verified, query_frontier, direction=direction)
            candidates: list[str] = []
            for edge in ordered:
                if edge.assertion_id is None:
                    continue
                if edge.assertion_id not in collected and len(collected) >= budget.max_edges:
                    break
                nxt = edge.object_key if direction == "out" else edge.subject_key
                is_new = nxt not in seen
                if is_new and len(seen) >= visited_cap:
                    continue
                collected[edge.assertion_id] = edge
                if is_new:
                    seen.add(nxt)
                    candidates.append(nxt)
            if not candidates:
                break
            allowed_next = await store.visible_graph_nodes(flt.scope, candidates)
            blocked_nodes.update(n for n in candidates if n not in allowed_next)
            next_frontier = [n for n in candidates if n in allowed_next]
            for node in next_frontier:
                if node not in step_node_set:
                    step_node_set.add(node)
                    step_nodes.append(node)
            frontier = next_frontier[: budget.frontier_limit]

    # 3단계: REQUIRES_FORM 1-hop(out) 전용
    if step_nodes and len(collected) < budget.max_edges:
        rem = budget.max_edges - len(collected)
        raw_forms = await graph.step_edges(
            flt, step_nodes, relation_type="requiresForm", direction="out", limit=rem
        )
        for edge in await _verify_step(
            store, flt, raw_forms, relation_type="requiresForm", direction="out", frontier_set=step_node_set
        ):
            if edge.assertion_id is not None and (edge.assertion_id in collected or len(collected) < budget.max_edges):
                collected[edge.assertion_id] = edge

    return list(collected.values()), frozenset(blocked_nodes)


def build_graph_meta(
    doc_id: str,
    title: str,
    edges: Sequence[GraphEdge],
    *,
    max_hops: int,
    blocked_intermediates: set[str] | frozenset[str] | None = None,
) -> dict | None:
    """명제 → 협업 그래프 메타(옛 ontology_graph_meta 모양). 메인기획 정제 스크립트의 precompile_ontology_graph_meta 와 같은
    규칙: precedes 를 양방향으로 max_hops 까지, 앞 단계 번호는 가장 먼 앞 거리 기준, 흐름 이름은 "제목 연계 절차".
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
            conflicts.append({"target_doc_id": o, **{key: cond.get(key) for key in ("clause_pair", "priority", "priority_doc_id")}})
    prev = _hops(doc_id, prev_adj, max_hops, blocked_intermediates=blocked_intermediates)
    nxt = _hops(doc_id, next_adj, max_hops, blocked_intermediates=blocked_intermediates)
    if not prev and not nxt and not conflicts:
        return None
    far = max((d for d, _ in prev), default=0)
    step = lambda n, d: {"step": n, "doc_id": d, **({"required_form_id": forms[d]} if d in forms else {})}  # noqa: E731
    return {"workflow_name": f"{title} 연계 절차" if prev or nxt else "", "current_step": far + 1,
            "prev_steps": [step(far - d + 1, x) for d, x in sorted(prev, key=lambda h: (-h[0], h[1]))],
            "next_steps": [step(far + 1 + d, x) for d, x in sorted(nxt, key=lambda h: (h[0], h[1]))],
            "conflicts": conflicts}


def _pair(source_doc_id: str, conflict: dict, docs: Mapping[str, GraphDoc]) -> Pair:
    ids = (source_doc_id, conflict["target_doc_id"])
    return Pair(tuple(Side(d, docs[d].title, docs[d].dept_owner, docs[d].security_level, docs[d].allowed_depts) for d in ids),
                split_clauses(conflict["clause_pair"] or ""), conflict["priority"], conflict["priority_doc_id"])


def filter_graph(source_doc_id: str, meta: dict, docs: Mapping[str, GraphDoc]) -> dict | None:
    """`docs`(볼 수 있는 문서)로 그래프를 거릅니다(설계 §5). 단계에는 source_doc_id · 제목 · 소관 부서(dept_code)를 더하고,
    충돌은 `Pair` 로 바꿉니다(카드의 글은 회사 설정을 아는 답변 · 원문 화면이 `conflict_priority` 로 만듦).
    번호는 남은 단계로 다시 매기고, 남은 것이 없으면 None(그래프 없음): 빈 번호나 빈 흐름도는 숨은 문서가 있다는 힌트(시나리오 112줄).
    - 단계: 볼 수 없는 문서는 뺌. 볼 수 있는 폐기 문서는 남기고 is_active 를 다시 채움.
    - 서식(required_form_id)·충돌: 가리키는 문서가 볼 수 있는 현행일 때만 남김(서식은 키만 뺌).
      둘 다 is_active 가 없어 폐기 문서가 표시 없이 열리거나 병기되기 때문"""
    out = dict(meta)
    for key in ("prev_steps", "next_steps"):
        if key in meta:
            out[key] = [{**{k: v for k, v in s.items() if k != "required_form_id" or _is_current(docs, v)},
                         "title": docs[s["doc_id"]].title, "dept_code": docs[s["doc_id"]].dept_owner,
                         "is_active": docs[s["doc_id"]].is_active, "source_doc_id": source_doc_id}
                        for s in meta[key] if s.get("doc_id") in docs]
    if "conflicts" in meta:
        out["conflicts"] = [_pair(source_doc_id, c, docs) for c in meta["conflicts"]
                            if _is_current(docs, c["target_doc_id"]) and source_doc_id in docs]
    if not _steps(out):
        return {**out, "workflow_name": "", "current_step": 1} if out.get("conflicts") else None
    return _renumbered(out)


def _is_current(docs: Mapping[str, GraphDoc], doc_id: str) -> bool:
    return doc_id in docs and docs[doc_id].is_active


def _renumbered(meta: dict) -> dict:
    """단계와 지금 단계의 번호를 1부터 빈 데 없이. 같은 번호였던 단계는 같은 번호로."""
    kept = sorted({meta["current_step"], *(s["step"] for s in _steps(meta))})
    number = {old: new for new, old in enumerate(kept, 1)}
    return {**meta, "current_step": number[meta["current_step"]],
            **{key: [{**s, "step": number[s["step"]]} for s in meta[key]] for key in ("prev_steps", "next_steps")}}


def _steps(meta: dict) -> list[dict]:
    return [s for key in ("prev_steps", "next_steps") for s in meta.get(key, [])]


def _step_doc_ids(meta: dict) -> list[str]:
    return [s["doc_id"] for s in _steps(meta) if s.get("doc_id")]


def _referenced_ids(meta: dict) -> set[str]:
    """그래프가 가리키는 모든 문서: 단계·서식·충돌 상대."""
    ids = [*(s.get("doc_id") for s in _steps(meta)), *(s.get("required_form_id") for s in _steps(meta)),
           *(c.get("target_doc_id") for c in meta.get("conflicts", []))]
    return {i for i in ids if i}
