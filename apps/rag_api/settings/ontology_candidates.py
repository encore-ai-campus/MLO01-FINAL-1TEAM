"""사전 후보 검수: 목록 · 상세 · 승인 · 반려(정책 설정화 계획 2.1, 1.0 밖). LLM 후보와 부서 관리자 요청이 같이 씀.

- 숨김: 출처(LLM 후보의 출처 문서, 있는 개념 후보면 그 개념의 출처 문서)가 요청자가 못 보는 문서면 없는 후보처럼(목록에 없음, 404).
  판정은 용어 사전과 같은 `document_view.view_sql(who.view, "d")`. 관리 목록을 지나가는 사람이 아니면 요청 때 범위가 불분명한 후보도 닫히고,
  LLM 후보는 뽑은 때의 값까지 볼 수 있어야 보임(`_drawn_seen_sql`). 내용은 정해진 항목 · 꼴만 내고(`_shown`), 관련 문서 ID 도 같은 판정으로 빼고 보여 줌.
  변경 요청의 응답(제출 · 내 요청)은 `own_candidates` 와 `_shown` 을 지남.
- 수정 후보는 표기 · 동의어 · 설명만(`CandidateUpdate`, 경계 계약 `dict_candidate`) — 관련 문서 · 열람 값을 바꾸지 않음.
- 승인: 작업 행 `FOR UPDATE` → `pending` 아니면 409 → `op` 별로 용어 사전 서비스(`ontology_admin`)의 추가 · 수정 · 회수를
  같은 트랜잭션에서 부름(검사 · 사전 잠금 · `dict_update` 감사는 그쪽, 감사에 task_id · origin 을 더함) → 결정 열.
  update · revoke 는 요청 때 값(`before`)과 열람 범위(`scope`, `request_scope`)를 잠근 행과 대조해 다르면 409. `scope` 는
  출처 문서 ID 가 있어 어느 응답에도 내지 않음.
  `origin` 으로 갈라지지 않음(출처 종류 `SOURCE_TYPES` 만 씀) — 부서 관리자 요청 모듈을 빼도 이 승인은 그대로.
- 반려: 결정 열(`rejected` · 사유)만. 사전을 바꾸지 않아 이벤트 로그 대상이 아님(계획 9.1), 운영 로그에도 쓰지 않음.
"""
import json
from dataclasses import replace
from types import UnionType
from typing import Annotated, Literal, Union, get_args, get_origin
from uuid import UUID

from pydantic import BaseModel, ValidationError

from rag_api.contracts.common import page_cursor, page_key
from rag_api.contracts.ontology import Concept
from rag_api.contracts.ontology_candidates import (
    Candidate,
    CandidateApproveRequest,
    CandidateApproveResponse,
    CandidateListQuery,
    CandidateListResponse,
    CandidateRejectRequest,
    CandidateResponse,
)
from rag_api.documents.admin.common import _conflict, _to_kst
from rag_api.settings import ontology_admin
from rag_api.settings.ontology_admin import ACL_FIELDS, WHOLE_DEPTS, Edit, _pii
from rag_shared.concept_access import concept_view_sql
from rag_shared.concept_candidates import (
    CONCEPT_TASK,
    SOURCE_TYPES,
    TASK_TYPES,
    CandidatePayload,
    CandidateScope,
    CandidateUpdate,
    may_add_words,
    request_scope,
    still_for_the_same_people,
)
from rag_shared.concept_input import ConceptCreateRequest, cleaned
from rag_shared.dictionary_lock import lock_dictionary
from rag_shared.errors import ApiError
from rag_shared.policy.document_view import Reader, passes_unseen, view_sql
from rag_shared.policy.protection import Gate
from rag_shared.policy.protection_sql import derivable_sql
from rag_shared.sql import Sql, render

# 있는 개념 후보(작업 종류나 op 어느 한쪽이라도)와 승인되어 개념이 된 새 용어는 개념 출처도 숨김에 걸림. hidden_doc_ids = 내용(values · before)의 관련 문서
# ID 중 보는 사람이 볼 수 없는 것(_shown 이 뺌, 용어 사전의 관련 문서 숨김과 같은 규칙). concept_* 와 source_doc_type 은 그 개념의 지금 값(내 요청이 옛 값을 낼지 정함, 응답에 없음)
CANDIDATES_SQL = """
SELECT t.task_id, t.task_type, t.target_type, t.target_id, t.target_dept_owner, t.reason, t.payload_json::text AS payload,
       t.status, t.decided_by, t.decision_note, t.decided_at, t.created_at,
       ARRAY(SELECT j.v #>> '{}' FROM jsonb_path_query(t.payload_json, 'lax $.*.related_doc_ids[*]') AS j(v)
             WHERE EXISTS (SELECT 1 FROM document d WHERE d.doc_id = j.v #>> '{}' AND NOT {visible})) AS hidden_doc_ids,
       c.security_level AS concept_level, c.allowed_depts AS concept_depts, s.doc_type AS source_doc_type
FROM review_task t
LEFT JOIN ontology_concept c ON c.concept_id = CASE
    WHEN t.task_type = {concept_task} OR t.payload_json->>'op' IS DISTINCT FROM 'create' THEN t.target_id
    WHEN t.status = 'approved' THEN t.payload_json #>> '{values,concept_id}' END
LEFT JOIN document s ON s.doc_id = c.source_doc_id
WHERE t.task_type = ANY({types}::text[])
  AND NOT EXISTS (SELECT 1 FROM document d WHERE d.doc_id IN (t.payload_json->>'source_doc_id', c.source_doc_id) AND NOT {visible})
  {extra_acl}
  {filters}
{tail}
"""
# 출처 문서의 지금 열람 값. A급({derivable} 이 뺌)이거나 현행 판이 없으면 행 없음
SOURCE_DOC_SQL = """
SELECT security_level, allowed_depts, doc_type FROM document
WHERE doc_id = {doc_id} AND {derivable} AND current_version_id IS NOT NULL FOR SHARE
"""
# 새 용어 후보의 출처 문서가 있는지. 못 보는 출처는 `CANDIDATES_SQL` 이 이미 뺌
SOURCE_SEEN_SQL = "EXISTS (SELECT 1 FROM document d WHERE d.doc_id = t.payload_json->>'source_doc_id')"
DECIDE_SQL = "UPDATE review_task SET status = $2, decided_by = $3, decision_note = $4, decided_at = now() WHERE task_id = $1"


def _candidate(row) -> dict:
    return {**dict(row), "payload": json.loads(row["payload"]), "decided_at": _to_kst(row["decided_at"]),
            "created_at": _to_kst(row["created_at"])}


def _texts(value) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


# 저장값 꼴 → 검사. 객체가 아닌 칸은 null 도 받음
_SHAPES = {"text": lambda value: value is None or isinstance(value, str), "texts": lambda value: value is None or _texts(value),
           "object": lambda value: isinstance(value, dict)}


def _shape(annotation, name: str) -> str:
    """필드 타입이 받는 저장값 꼴: 글(str · 글자 Literal · UUID) · 글 목록 · 객체(None 허용은 무관). 그 밖은 TypeError —
    표는 import 때 만들어지므로 모델에 모르는 타입을 더하면 기동 · 시험 수집이 멈춤(정상 값이 응답에서 말없이 빠지지 않게)."""
    origin, args = get_origin(annotation), get_args(annotation)
    if origin is Annotated:
        return _shape(args[0], name)
    if origin in (Union, UnionType) and len(shapes := {_shape(a, name) for a in args if a is not type(None)}) == 1:
        return shapes.pop()
    if annotation in (str, UUID):
        return "text"
    if origin is Literal and all(isinstance(a, str) for a in args):
        return "text"
    if origin is list and _shape(args[0], name) == "text":
        return "texts"
    if dict in (annotation, origin):
        return "object"
    raise TypeError(f"사전 후보 응답이 모르는 필드 타입: {name}: {annotation!r}")


def _fields(model: type[BaseModel], *, objects: bool = True) -> dict:
    """응답에 낼 필드 → 꼴 검사. `Field(exclude=True)` 필드(요청 때 열람 범위 `scope`)는 표에 없어 `_shown` 이 뺌."""
    shapes = {name: _shape(f.annotation, name) for name, f in model.model_fields.items() if not f.exclude}
    if not objects and (inner := [name for name, shape in shapes.items() if shape == "object"]):
        raise TypeError(f"개념 필드에 객체 꼴(숨길 문서 ID 찾기 SQL 은 한 단계 깊이만): {inner}")
    return {name: _SHAPES[shape] for name, shape in shapes.items()}


PAYLOAD_FIELDS = _fields(CandidatePayload)
CONCEPT_FIELDS = _fields(ConceptCreateRequest, objects=False) | {"status": _SHAPES["text"]}  # before 의 회수 요청 때 상태


def _picked(data, fields: dict, hidden: set[str]) -> dict:
    """정해진 키 중 꼴이 맞는 것만 저장 순서대로. 객체(values · before)는 개념 필드로, 관련 문서 ID 는 숨길 것을 뺌."""
    if not isinstance(data, dict):
        return {}
    picked = {name: value for name, value in data.items() if name in fields and fields[name](value)}
    for name, value in picked.items():
        if isinstance(value, dict):
            picked[name] = _picked(value, CONCEPT_FIELDS, hidden)
    if picked.get("related_doc_ids"):
        picked["related_doc_ids"] = [d for d in picked["related_doc_ids"] if d not in hidden]
    return picked


def _hides_unknown(who: Reader | None, payload) -> bool:
    if who is None or not who.view.type_restricted:
        return False
    scope = payload.get("scope") if isinstance(payload, dict) else None
    if not isinstance(scope, dict) or scope.get("source_doc_id") is None:
        return False
    return not isinstance(scope.get("source_doc_type"), str)


def _shown(task: dict, who: Reader | None = None) -> dict:
    """응답에 낼 후보: 정해진 항목만, 숨길 관련 문서 ID 제외. 종류 미상 옛 후보의 `before` · 자유 입력 칸은 종류 제한자에게 가림."""
    hidden = set(task.pop("hidden_doc_ids", ()))
    raw = task["payload"]
    picked = _picked(raw, PAYLOAD_FIELDS, hidden)
    out = task | {"payload": picked}
    if _hides_unknown(who, raw):
        picked.pop("before", None)
        out["reason"], out["decision_note"] = None, None
    return out


def _opt_acl(box: str, level_key: str, depts_key: str, vis: Sql) -> Sql:
    return (Sql(f" AND (jsonb_typeof(t.payload_json->'{box}') IS DISTINCT FROM 'object'"
                f" OR t.payload_json->'{box}'->>'{level_key}' IS NULL"
                f" OR jsonb_typeof(t.payload_json->'{box}'->'{depts_key}') IS DISTINCT FROM 'array' OR ") + vis + Sql(")"))


def _admin_acl_sql(who: Reader) -> Sql:
    arr = lambda box, key: f"ARRAY(SELECT jsonb_array_elements_text(t.payload_json->'{box}'->'{key}'))"
    doc_type = "t.payload_json->'scope'->>'source_doc_type'"
    c_vis = concept_view_sql(who.view, "c.security_level", "c.allowed_depts", "s.doc_type")
    s_vis = concept_view_sql(who.view, "t.payload_json->'scope'->>'security_level'", arr("scope", "allowed_depts"), doc_type)
    ss_vis = concept_view_sql(who.view, "t.payload_json->'scope'->>'source_security_level'", arr("scope", "source_allowed_depts"), doc_type)
    v_vis = concept_view_sql(who.view, "t.payload_json->'values'->>'security_level'", arr("values", "allowed_depts"))
    return (Sql(" AND (c.concept_id IS NULL OR ") + c_vis + Sql(")")
            + _opt_acl("scope", "security_level", "allowed_depts", s_vis)
            + _opt_acl("scope", "source_security_level", "source_allowed_depts", ss_vis)
            + _opt_acl("values", "security_level", "allowed_depts", v_vis))


def _json_texts(path: str) -> Sql:
    return Sql(f"ARRAY(SELECT j.v #>> '{{}}' FROM jsonb_path_query(t.payload_json, 'lax $.{path}[*]') AS j(v))")


def _proposed_depts_sql() -> Sql:
    """새 용어 후보가 적은 열람 부서. C · D 는 서버가 채우는 값(`ontology_admin._acl`)."""
    whole = Sql("CASE t.payload_json #>> '{values,security_level}'")
    for level, depts in WHOLE_DEPTS.items():
        whole += Sql(" WHEN $? THEN $?::text[]", (level, depts))
    return whole + Sql(" ELSE ") + _json_texts("values.allowed_depts") + Sql(" END")


def _asked_sql(scope: Sql, proposed: Sql) -> Sql:
    """요청 때 값: 적어 둔 `scope`, 부서 관리자의 새 용어는 적어 낸 값. 둘 다 아니면 NULL."""
    return (Sql("CASE WHEN jsonb_typeof(t.payload_json->'scope') = 'object' THEN ") + scope
            + Sql(" WHEN t.payload_json->>'op' = 'create' AND t.payload_json->>'origin' = 'dept_manager' THEN ") + proposed + Sql(" END"))


def _seen_sql(who: Reader) -> Sql:
    """후보의 개념을 지금 값과 요청 때 값 둘 다로 볼 수 있는지(문서가 지금 값과 그 판의 값을 둘 다 보는 것과 같음). 알 수 없으면 닫힘."""
    kind = Sql("s.doc_type")
    concept = concept_view_sql(who.view, Sql("c.security_level"), Sql("c.allowed_depts"), kind)
    now = (Sql("CASE WHEN c.concept_id IS NOT NULL THEN ") + concept
           + Sql(" WHEN t.task_type = $? OR t.payload_json->>'op' IS DISTINCT FROM 'create' OR t.status = 'approved' THEN FALSE", (CONCEPT_TASK,))
           + Sql(f" WHEN t.payload_json->>'source_doc_id' IS NOT NULL THEN {SOURCE_SEEN_SQL} ELSE TRUE END"))
    level = _asked_sql(Sql("t.payload_json #>> '{scope,security_level}'"), Sql("t.payload_json #>> '{values,security_level}'"))
    depts = _asked_sql(_json_texts("scope.allowed_depts"), _proposed_depts_sql())
    return Sql("AND coalesce(") + now + Sql(" AND ") + level + Sql(" IS NOT NULL AND ") + concept_view_sql(who.view, level, depts, kind) + Sql(", FALSE) ")


def _drawn_seen_sql(who: Reader) -> Sql:
    """관리 목록을 지나가는 사람에게도 LLM 후보는 뽑은 때의 값까지 볼 수 있을 때만: 설명이 문서의 본문에서 온 글(22차 회신 82줄, 본문 비노출).
    모든 부서를 보는 사람(기본)은 뽑은 때도 볼 수 있던 것이라 묻지 않음(적어 둔 값이 손상된 후보도 반려할 수 있게)."""
    if who.view.every_dept:
        return Sql("")
    return Sql("AND (t.payload_json->>'origin' IS DISTINCT FROM 'llm' OR (TRUE ") + _seen_sql(who) + Sql(")) ")


async def _candidates(conn, who: Reader, filters: Sql, tail: Sql) -> list[dict]:
    """사전 편집 · 후보 검수 조회: 출처 문서 + 개념 · 후보 자체 ACL 이 `LIMIT` 앞에서 걸림."""
    extra = _admin_acl_sql(who) + Sql(" ") + (_drawn_seen_sql(who) if passes_unseen(Gate.RECORD, who) else _seen_sql(who))
    sql, args = render(CANDIDATES_SQL, concept_task=CONCEPT_TASK, types=list(TASK_TYPES),
                       visible=view_sql(who.view, "d"), extra_acl=extra, filters=filters, tail=tail)
    return [_candidate(r) for r in await conn.fetch(sql, *args)]


async def own_candidates(conn, who: Reader, filters: Sql, tail: Sql) -> list[dict]:
    """부서장의 '내 요청' 조회: 출처 문서 숨김만 `LIMIT` 앞에서 걸고 본인 요청의 상태 · 값은 유지(`before` 는 `_mine` 이 가림)."""
    sql, args = render(CANDIDATES_SQL, concept_task=CONCEPT_TASK, types=list(TASK_TYPES),
                       visible=view_sql(who.view, "d"), extra_acl=Sql(""), filters=filters, tail=tail)
    return [_candidate(r) for r in await conn.fetch(sql, *args)]


async def _task(conn, who, task_id: UUID, *, lock: bool = False) -> dict:
    rows = await _candidates(conn, who, Sql("AND t.task_id = $?", (task_id,)), Sql(" FOR UPDATE OF t" if lock else ""))
    return found_task(rows)


def found_task(rows: list[dict]) -> dict:
    if not rows:
        raise ApiError(404, "NOT_FOUND", "사전 후보를 찾을 수 없습니다.")
    return rows[0]


def next_page(query, rows: list[dict]) -> tuple[list[dict], str | None]:
    """`limit + 1` 건을 읽은 결과에서 이 쪽과 다음 쪽 커서(뒤가 없으면 None). 사전 후보 목록 · 내 요청이 같이 씀."""
    page = rows[:query.limit]
    if len(rows) <= query.limit:
        return page, None
    return page, page_cursor(query.page(), page[-1]["created_at"], page[-1]["task_id"])


async def list_candidates(pool, query: CandidateListQuery, who: Reader, trace_id: str) -> CandidateListResponse:
    filters = Sql("AND t.status = $?", (query.status,))
    if key := page_key(query.cursor, query.page()):  # 순서(created_at, task_id) 열쇠라 넘기는 사이 결정해도 건너뛰지 않음
        filters += Sql(" AND (t.created_at, t.task_id) > ($?, $?)", key)
    async with pool.acquire() as conn:
        rows = await _candidates(conn, who, filters, Sql("ORDER BY t.created_at, t.task_id LIMIT $?", (query.limit + 1,)))
    page, cursor = next_page(query, rows)
    return CandidateListResponse(candidates=[Candidate(**_shown(r, who)) for r in page], next_cursor=cursor, trace_id=trace_id)


async def get_candidate(pool, task_id: UUID, who: Reader, trace_id: str) -> CandidateResponse:
    async with pool.acquire() as conn:
        row = await _task(conn, who, task_id)
    return CandidateResponse(**_shown(row, who), trace_id=trace_id)


def _parsed(model: type[BaseModel], data, **context):
    """저장된 후보 내용 검사. 맞지 않으면 승인할 수 없는 후보(409, 반려로 닫음)."""
    try:
        return model.model_validate(data, context=context)
    except ValidationError:
        raise _conflict("CANDIDATE_INVALID", "후보 내용이 사전 형식에 맞지 않습니다.") from None


async def _locked_pending(conn, edit: Edit, task_id: UUID) -> dict:
    task = await _task(conn, edit.who, task_id, lock=True)
    if task["status"] != "pending":
        raise _conflict("CANDIDATE_DECIDED", "이미 결정한 후보입니다.", status=task["status"])
    return task


async def _source(conn, doc_id: str) -> dict:
    """출처 문서의 지금 열람 값과 종류(후보에 적힌 값은 쓰지 않음). A급이거나 현행 판이 없으면 409(계획 2.1 승인 규칙 2)."""
    await lock_dictionary(conn, shared=False)  # 문서 행 잠금보다 먼저(dictionary_lock 순서)
    sql, args = render(SOURCE_DOC_SQL, doc_id=doc_id, derivable=derivable_sql("document"))
    doc = await conn.fetchrow(sql, *args)
    if doc is None:
        raise _conflict("SOURCE_UNAVAILABLE", "출처 문서가 A급이거나 현행 판이 없습니다.")
    return dict(doc)


def _same_scope(current: CandidateScope, stored: CandidateScope) -> bool:
    """요청 때 열람 범위 대조. 종류(`source_doc_type`)가 없는 구버전 행은 종류만 빼고 나머지 범위로 견줌."""
    if stored.source_doc_type is None and current.source_doc_type is not None:
        return current.model_copy(update={"source_doc_type": None}) == stored
    return current == stored


async def _check_before(conn, edit: Edit, concept_id: str, payload: CandidatePayload) -> dict:
    """요청 때 값(`before`)이나 열람 범위(`scope`)가 잠근 행과 하나라도 다르면 409(낡은 요청, 계획 2.1). 무엇이 바뀌었는지는
    알리지 않음(바뀐 등급 · 부서 · 문서 ID 가 요청한 부서 밖일 수 있음). 잠근 개념을 돌려줌."""
    current = await ontology_admin.locked_live(conn, edit, concept_id)
    stored = ontology_admin.stored_values(current)
    if not _same_scope(request_scope(current), payload.scope) or any(stored.get(name) != value for name, value in payload.before.items()):
        raise _conflict("CONCEPT_CHANGED", "요청 뒤 개념 값이 바뀌었습니다.")
    return current


async def _checked_concept(conn, edit: Edit, concept_id: str, payload: CandidatePayload) -> None:
    """요청 때와 같은 개념인지, 그리고 LLM 이 말을 뽑은 문서를 용어를 보는 사람이 지금도 모두 볼 수 있는지(`may_add_words`). 그사이 A급이 되거나
    내려갔거나 부서가 좁아졌거나 회사가 그 종류의 보기를 좁혔으면 409. 말을 뽑은 문서를 개념보다 먼저 잠금."""
    drawn = None if payload.source_doc_id is None else await _source(conn, payload.source_doc_id)
    concept = await _check_before(conn, edit, concept_id, payload)
    if drawn is not None and not may_add_words(drawn, concept, edit.view):
        raise _conflict("SOURCE_UNAVAILABLE", "출처 문서를 볼 수 있는 사람이 용어를 볼 수 있는 사람보다 적습니다.")


def _source_values(source: dict, payload: CandidatePayload) -> dict:
    """새 용어의 출처와 열람 값(문서의 지금 값). 뽑은 때 못 보던 사람이 지금 문서를 볼 수 있으면 409: 후보의 설명은 그때의 글에서 왔고,
    검수하는 사람은 그사이 문서가 넓어진 것을 알 수 없음(경계 계약 1.3 "지금 값과 이 값을 둘 다"). 새 판에서 다시 뽑힘."""
    if payload.scope is not None and not still_for_the_same_people(source, payload.scope):
        raise _conflict("SOURCE_ACCESS_CHANGED", "후보를 뽑은 뒤 출처 문서를 볼 수 있는 사람이 달라졌습니다. 반려해 주세요.")
    return {"source_doc_id": payload.source_doc_id} | {name: source[name] for name in ACL_FIELDS}


async def _create(conn, edit: Edit, task: dict, payload: CandidatePayload) -> tuple[dict, list[str]]:
    sent = ontology_admin.create_fields(edit, _parsed(ConceptCreateRequest, payload.values))
    sent["description"], warnings = _pii("description", sent["description"], edit.pii_block)
    if payload.source_doc_id is not None:
        sent |= _source_values(await _source(conn, payload.source_doc_id), payload)
    concept = await ontology_admin.insert_concept(conn, edit, sent | {"source_type": SOURCE_TYPES[payload.origin]})
    return concept, warnings


async def _update(conn, edit: Edit, task: dict, payload: CandidatePayload) -> tuple[dict, list[str]]:
    sent = cleaned(_parsed(CandidateUpdate, payload.values).model_dump(exclude_unset=True), edit.limits)
    warnings = []
    if "description" in sent:
        sent["description"], warnings = _pii("description", sent["description"], edit.pii_block)
    await _checked_concept(conn, edit, task["target_id"], payload)
    return await ontology_admin.apply_update(conn, edit, task["target_id"], sent), warnings


async def _revoke(conn, edit: Edit, task: dict, payload: CandidatePayload) -> tuple[dict, list[str]]:
    reason, warnings = _pii("reason", task["reason"], edit.pii_block)
    await _check_before(conn, edit, task["target_id"], payload)
    return await ontology_admin.apply_revoke(conn, edit, task["target_id"], reason), warnings


APPLY = {"create": _create, "update": _update, "revoke": _revoke}


async def approve_candidate(edit: Edit, task_id: UUID, body: CandidateApproveRequest) -> CandidateApproveResponse:
    note, warnings = _pii("note", body.note, edit.pii_block)
    async with edit.pool.acquire() as conn, conn.transaction():
        task = await _locked_pending(conn, edit, task_id)
        payload = _parsed(CandidatePayload, task["payload"], task_type=task["task_type"])
        tagged = replace(edit, audit={"task_id": str(task_id), "origin": payload.origin})
        concept, more = await APPLY[payload.op](conn, tagged, task, payload)
        await conn.execute(DECIDE_SQL, task_id, "approved", edit.ctx.user_id, note)
        decided = _shown(await _task(conn, edit.who, task_id), edit.who)
    return CandidateApproveResponse(**decided, concept=Concept(**concept), warnings=[*dict.fromkeys(warnings + more)],
                                    trace_id=edit.trace_id)


async def reject_candidate(edit: Edit, task_id: UUID, body: CandidateRejectRequest) -> CandidateResponse:
    reason, warnings = _pii("reason", body.reason, edit.pii_block)
    async with edit.pool.acquire() as conn, conn.transaction():
        await _locked_pending(conn, edit, task_id)
        await conn.execute(DECIDE_SQL, task_id, "rejected", edit.ctx.user_id, reason)
        decided = _shown(await _task(conn, edit.who, task_id), edit.who)
    return CandidateResponse(**decided, warnings=warnings, trace_id=edit.trace_id)
