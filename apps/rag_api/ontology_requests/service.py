"""부서 관리자의 사전 변경 요청: 제출 · 내 요청 · 고를 개념(정책 설정화 계획 2.2, `auth.md` "요청 제출만").

- 제출은 사전 후보 검수(`settings/ontology_candidates`)와 같은 꼴로 `review_task` 에 한 줄(`origin = dept_manager`,
  `target_type = concept_request`, `target_dept_owner` = 요청자 주 부서). 적용은 그쪽 승인 뒤라 여기서는 사전을 바꾸지 않음 →
  감사 · 운영 로그 없음(요청은 `review_task` 행 한 곳). 제출 응답 · 내 요청은 사전 후보 목록과 같은 조회(`read_candidates`)라
  출처가 요청자 소속 밖 A급이 된 요청은 없는 요청처럼 빠짐.
- 자기 부서 몫만: 고칠 개념은 용어 사전에서 볼 수 있는 것(`ontology_admin._concepts`) 중 승인된 C · D 와 열람 부서에 자기 부서가 있는 B.
  새 개념의 소관은 요청자 주 부서, 등급 · 열람 부서는 용어 사전의 짝 규칙(`_acl`) 안에서 B 면 자기 부서 하나.
- 내 요청의 `before` 는 그 개념을 지금 볼 수 있을 때만. 같은 표기의 B급 요청은 부서마다 따로(다른 부서에 대기 요청이 있는지 드러나지 않게).
- 문서 ID 를 내지 않음: 고를 개념은 `RequestableConcept`(관련 · 출처 문서 없음), 수정 요청의 `before` 는 표기 · 동의어 · 설명뿐,
  요청 때 열람 범위 `scope`(출처 문서 ID 포함)는 저장만 하고 응답에 없음.
  문서 ID 를 받지도 않음: 새 개념 요청의 `related_doc_ids` 는 422(관련 문서는 승인 뒤 관리자가 붙임).
"""
import json

import asyncpg

from rag_api.contracts.common import page_key
from rag_api.contracts.ontology_candidates import Candidate, CandidateResponse
from rag_api.documents.admin.common import _conflict
from rag_api.ontology_requests.contracts import (
    ChangeRequest,
    CreateChange,
    MineQuery,
    MineResponse,
    RequestableConcept,
    RequestableConceptList,
)
from rag_api.settings import ontology_admin
from rag_api.settings.ontology_admin import WHOLE_DEPTS, Edit, _acl, _concepts, _pii
from rag_api.settings.ontology_candidates import found_task, next_page, own_candidates, shown_candidate
from rag_shared.concept_access import concept_in_view
from rag_shared.concept_candidates import TASK_TYPES, candidate_key, request_scope
from rag_shared.concept_input import cleaned, invalid
from rag_shared.errors import ApiError
from rag_shared.policy.document_view import Reader
from rag_shared.sql import Sql

ORIGIN = "dept_manager"
TARGET_TYPE = "concept_request"  # 야간 LLM 후보 500건 셈에서 빠짐(경계 계약 1.3)
NEW_TASK, CONCEPT_TASK = TASK_TYPES
INSERT_SQL = ("INSERT INTO review_task (task_type, target_type, target_id, target_dept_owner, reason, payload_json)"
              " VALUES ($1, $2, $3, $4, $5, $6::jsonb) RETURNING task_id")


def _own_sql(dept: str) -> Sql:
    return Sql(" AND c.status = 'approved' AND (c.security_level = ANY($?::text[]) OR $? = ANY(c.allowed_depts))",
               (list(WHOLE_DEPTS), dept))


def _check_own_acl(level: str, depts: list[str] | None, dept: str) -> None:
    if level not in WHOLE_DEPTS and depts != [dept]:
        raise invalid("allowed_depts", "부서 한정(B) 개념은 자기 부서만 열람 부서로 요청할 수 있습니다.")


def _scope_visible(who: Reader, payload) -> bool:
    scope = payload.get("scope") if isinstance(payload, dict) else None
    if not isinstance(scope, dict):
        return True
    level, depts = scope.get("security_level"), scope.get("allowed_depts")
    if not isinstance(level, str) or not isinstance(depts, list):
        return True
    return concept_in_view(who.view, level, depts, scope.get("source_doc_type"))


def _mine(who: Reader, task: dict) -> dict:
    """내 요청 한 줄. 요청 때 적어 둔 개념의 옛 값(`before`)은 그 개념의 지금 · 당시 범위를 모두 볼 수 있을 때만. 자기가 써낸 값(`values`)은 그대로."""
    raw = task["payload"]
    shown, level = shown_candidate(task, who), task["concept_level"]
    can_now = level is not None and concept_in_view(who.view, level, task["concept_depts"], task["source_doc_type"])
    if not (can_now and _scope_visible(who, raw)):
        shown["payload"].pop("before", None)
    return shown


async def _own_concept(conn, edit: Edit, concept_id: str) -> dict:
    rows = await _concepts(conn, edit.who, Sql(" AND c.concept_id = $?", (concept_id,)) + _own_sql(edit.ctx.dept_code))
    if not rows:
        raise ApiError(404, "NOT_FOUND", "요청할 수 있는 개념이 아닙니다.")
    return rows[0]


async def _change(conn, edit: Edit, body) -> tuple[str, str, dict, list[str]]:
    """(작업 종류, 대상 ID, 내용, 경고). 있는 개념의 before · scope 는 요청 때 값 · 열람 범위(승인 때 다르면 409).
    DB 없이 할 수 있는 검사(등급 짝 · 빈 수정 값)는 여기서, 부서 존재 · 표기 충돌은 승인 때 용어 사전 서비스가."""
    dept = edit.ctx.dept_code
    if isinstance(body, CreateChange):
        if "related_doc_ids" in body.values.model_fields_set:  # 다른 부서 B급 문서를 단 개념이 승인으로 생기지 않게
            raise invalid("related_doc_ids", "관련 문서는 요청하지 않습니다(승인 뒤 관리자가 용어 사전 수정으로 붙임).")
        values = ontology_admin.create_fields(edit, body.values) | {"dept_owner": dept}
        values["description"], warnings = _pii("description", values["description"], edit.pii_policy)
        values["allowed_depts"] = _acl(values["security_level"], values.get("allowed_depts"), set(values))
        _check_own_acl(values["security_level"], values["allowed_depts"], dept)
        key = candidate_key(values["canonical_term"], None if values["security_level"] in WHOLE_DEPTS else dept)
        return NEW_TASK, key, {"op": "create", "values": values}, warnings
    concept = await _own_concept(conn, edit, body.concept_id)
    scope = request_scope(concept).model_dump()  # 요청 때 열람 범위(승인 때 다르면 409)
    if body.op == "revoke":
        return CONCEPT_TASK, body.concept_id, {"op": "revoke", "before": {"status": concept["status"]}, "scope": scope}, []
    values = cleaned(body.values.model_dump(exclude_unset=True), edit.limits)
    warnings = []
    if "description" in values:
        values["description"], warnings = _pii("description", values["description"], edit.pii_policy)
    before = {name: concept[name] for name in values}
    return CONCEPT_TASK, body.concept_id, {"op": "update", "values": values, "before": before, "scope": scope}, warnings


async def submit(edit: Edit, body: ChangeRequest) -> CandidateResponse:
    reason, warnings = _pii("reason", body.reason, edit.pii_policy)
    async with edit.pool.acquire() as conn, conn.transaction():
        task_type, target_id, payload, more = await _change(conn, edit, body)
        payload |= {"origin": ORIGIN, "requested_by": str(edit.ctx.user_id)}
        try:
            task_id = await conn.fetchval(INSERT_SQL, task_type, TARGET_TYPE, target_id, edit.ctx.dept_code, reason,
                                          json.dumps(payload, ensure_ascii=False))
        except asyncpg.UniqueViolationError:
            raise _conflict("REQUEST_PENDING", "같은 대상의 처리 대기 요청이 있습니다.") from None
        row = found_task(await own_candidates(conn, edit.who, Sql("AND t.task_id = $?", (task_id,)), Sql("")))  # 그 사이 출처가 숨길 문서가 됐으면 404, 행도 되돌림
    return CandidateResponse(**_mine(edit.who, row), warnings=[*dict.fromkeys(warnings + more)], trace_id=edit.trace_id)


async def mine(pool, query: MineQuery, who: Reader, trace_id: str) -> MineResponse:
    """내 요청(최근 순 열쇠 커서). 출처 문서 숨김만 `LIMIT` 앞에서 걸고, 본인이 보낸 요청의 상태 · 값은 유지(볼 수 없는 `before` 만 가림)."""
    filters = Sql("AND t.target_type = $? AND t.payload_json->>'requested_by' = $?", (TARGET_TYPE, str(who.ctx.user_id)))
    if key := page_key(query.cursor, query.page()):
        filters += Sql(" AND (t.created_at, t.task_id) < ($?, $?)", key)
    async with pool.acquire() as conn:
        rows = await own_candidates(conn, who, filters, Sql("ORDER BY t.created_at DESC, t.task_id DESC LIMIT $?", (query.limit + 1,)))
    page, cursor = next_page(query, rows)
    return MineResponse(requests=[Candidate(**_mine(who, r)) for r in page], next_cursor=cursor, trace_id=trace_id)


async def concepts(pool, who: Reader, trace_id: str) -> RequestableConceptList:
    async with pool.acquire() as conn:
        rows = await _concepts(conn, who, _own_sql(who.ctx.dept_code))
    return RequestableConceptList(concepts=[RequestableConcept(**r) for r in rows], trace_id=trace_id)
