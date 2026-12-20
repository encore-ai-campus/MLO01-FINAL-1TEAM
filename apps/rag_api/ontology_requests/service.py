"""부서 관리자의 사전 변경 요청: 제출 · 내 요청 · 고를 개념(정책 설정화 계획 2.2, `auth.md` "요청 제출만").

- 제출은 사전 후보 검수(`settings/ontology_candidates`)와 같은 꼴로 `review_task` 에 한 줄(`origin = dept_manager`,
  `target_type = concept_request`, `target_dept_owner` = 요청자 주 부서). 적용은 그쪽 승인 뒤라 여기서는 사전을 바꾸지 않음 →
  감사 · 운영 로그 없음(요청은 `review_task` 행 한 곳).
- 자기 부서 몫만: 고칠 개념은 승인된 C · D 와 열람 부서에 자기 부서가 있는 B(소속 밖 A급 출처는 용어 사전과 같이 숨김),
  B 로 요청하는 열람 부서는 자기 부서 하나.
"""
import json

import asyncpg

from rag_api.contracts.ontology import Concept, ConceptListResponse, cleaned, invalid
from rag_api.contracts.ontology_candidates import TASK_TYPES, Candidate, CandidateResponse, candidate_key
from rag_api.documents.admin.common import _conflict
from rag_api.ontology_requests.contracts import ChangeRequest, CreateChange, MineQuery, MineResponse
from rag_api.settings import ontology_admin
from rag_api.settings.ontology_admin import ACL_FIELDS, WHOLE_DEPTS, Edit, _concepts, _pii
from rag_api.settings.ontology_candidates import _candidate
from rag_shared.errors import ApiError
from rag_shared.sql import Sql

ORIGIN = "dept_manager"
TARGET_TYPE = "concept_request"  # 야간 LLM 후보 500건 셈에서 빠짐(경계 계약 1.3)
NEW_TASK, CONCEPT_TASK = TASK_TYPES
ROW = ("task_id, task_type, target_type, target_id, target_dept_owner, reason, payload_json::text AS payload, status, decided_by,"
       " decision_note, decided_at, created_at")
INSERT_SQL = (f"INSERT INTO review_task (task_type, target_type, target_id, target_dept_owner, reason, payload_json)"
              f" VALUES ($1, $2, $3, $4, $5, $6::jsonb) RETURNING {ROW}")
MINE_SQL = (f"SELECT {ROW} FROM review_task WHERE task_type = ANY($1::text[]) AND target_type = $2"
            " AND payload_json->>'requested_by' = $3 ORDER BY created_at DESC, task_id LIMIT $4 OFFSET $5")


def _own_sql(dept: str) -> Sql:
    return Sql(" AND c.status = 'approved' AND (c.security_level = ANY($?::text[]) OR $? = ANY(c.allowed_depts))",
               (list(WHOLE_DEPTS), dept))


def _check_own_acl(level: str, depts: list[str] | None, dept: str) -> None:
    if level not in WHOLE_DEPTS and depts != [dept]:
        raise invalid("allowed_depts", "부서 한정(B) 개념은 자기 부서만 열람 부서로 요청할 수 있습니다.")


async def _own_concept(conn, edit: Edit, concept_id: str) -> dict:
    rows = await _concepts(conn, edit.ctx, Sql(" AND c.concept_id = $?", (concept_id,)) + _own_sql(edit.ctx.dept_code))
    if not rows:
        raise ApiError(404, "NOT_FOUND", "요청할 수 있는 개념이 아닙니다.")
    return rows[0]


async def _change(conn, edit: Edit, body) -> tuple[str, str, dict, list[str]]:
    """(작업 종류, 대상 ID, 내용, 경고). 있는 개념의 before 는 요청 때 저장값(승인 때 다르면 409)."""
    if isinstance(body, CreateChange):
        values = ontology_admin.create_fields(edit.policy, body.values)
        values["description"], warnings = _pii("description", values["description"], edit.pii_block)
        _check_own_acl(values["security_level"], values.get("allowed_depts"), edit.ctx.dept_code)
        return NEW_TASK, candidate_key(values["canonical_term"]), {"op": "create", "values": values}, warnings
    concept = ontology_admin.stored_values(await _own_concept(conn, edit, body.concept_id))
    if body.op == "revoke":
        return CONCEPT_TASK, body.concept_id, {"op": "revoke", "before": {"status": concept["status"]}}, []
    values = cleaned(body.values.model_dump(exclude_unset=True))
    warnings = []
    if "description" in values:
        values["description"], warnings = _pii("description", values["description"], edit.pii_block)
    if acl := [f for f in ACL_FIELDS if f in values]:
        if concept["source_doc_id"] is not None:
            raise invalid(acl[0], "출처 문서가 있는 개념의 열람 값은 출처 문서를 따릅니다.")
        _check_own_acl(values.get("security_level", concept["security_level"]), values.get("allowed_depts", concept["allowed_depts"]),
                       edit.ctx.dept_code)
    before = {name: concept[name] for name in values}
    return CONCEPT_TASK, body.concept_id, {"op": "update", "values": values, "before": before}, warnings


async def submit(edit: Edit, body: ChangeRequest) -> CandidateResponse:
    reason, warnings = _pii("reason", body.reason, edit.pii_block)
    async with edit.pool.acquire() as conn:
        task_type, target_id, payload, more = await _change(conn, edit, body)
        payload |= {"origin": ORIGIN, "requested_by": str(edit.ctx.user_id)}
        try:
            row = await conn.fetchrow(INSERT_SQL, task_type, TARGET_TYPE, target_id, edit.ctx.dept_code, reason,
                                      json.dumps(payload, ensure_ascii=False))
        except asyncpg.UniqueViolationError:
            raise _conflict("REQUEST_PENDING", "같은 대상의 처리 대기 요청이 있습니다.") from None
    return CandidateResponse(**_candidate(row), warnings=[*dict.fromkeys(warnings + more)], trace_id=edit.trace_id)


async def mine(pool, query: MineQuery, ctx, trace_id: str) -> MineResponse:
    async with pool.acquire() as conn:
        rows = await conn.fetch(MINE_SQL, list(TASK_TYPES), TARGET_TYPE, str(ctx.user_id), query.limit, query.offset)
    return MineResponse(requests=[Candidate(**_candidate(r)) for r in rows], trace_id=trace_id)


async def concepts(pool, ctx, trace_id: str) -> ConceptListResponse:
    async with pool.acquire() as conn:
        rows = await _concepts(conn, ctx, _own_sql(ctx.dept_code))
    return ConceptListResponse(concepts=[Concept(**r) for r in rows], trace_id=trace_id)
