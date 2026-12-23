"""부서 관리자의 사전 변경 요청: 제출 · 내 요청 · 고를 개념(정책 설정화 계획 2.2, `auth.md` "요청 제출만").

- 제출은 사전 후보 검수(`settings/ontology_candidates`)와 같은 꼴로 `review_task` 에 한 줄(`origin = dept_manager`,
  `target_type = concept_request`, `target_dept_owner` = 요청자 주 부서). 적용은 그쪽 승인 뒤라 여기서는 사전을 바꾸지 않음 →
  감사 · 운영 로그 없음(요청은 `review_task` 행 한 곳).
- 자기 부서 몫만: 고칠 개념은 승인된 C · D 와 열람 부서에 자기 부서가 있는 B(소속 밖 A급 출처는 용어 사전과 같이 숨김).
  새 개념의 소관은 요청자 주 부서, 등급 · 열람 부서는 용어 사전의 짝 규칙(`_acl`) 안에서 B 면 자기 부서 하나.
- 문서 ID 를 내지 않음: 고를 개념은 `RequestableConcept`(관련 · 출처 문서 없음), 수정 요청의 `before` 는 표기 · 동의어 · 설명뿐.
  문서 ID 를 받지도 않음: 새 개념 요청의 `related_doc_ids` 는 422(관련 문서는 승인 뒤 관리자가 붙임).
"""
import json

import asyncpg

from rag_api.contracts.common import page_key
from rag_api.contracts.ontology import cleaned, invalid
from rag_api.contracts.ontology_candidates import TASK_TYPES, Candidate, CandidateResponse, candidate_key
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
from rag_api.settings.ontology_candidates import _candidate, _shown, next_page
from rag_shared.errors import ApiError
from rag_shared.sql import Sql

ORIGIN = "dept_manager"
TARGET_TYPE = "concept_request"  # 야간 LLM 후보 500건 셈에서 빠짐(경계 계약 1.3)
NEW_TASK, CONCEPT_TASK = TASK_TYPES
ROW = ("task_id, task_type, target_type, target_id, target_dept_owner, reason, payload_json::text AS payload, status, decided_by,"
       " decision_note, decided_at, created_at")
INSERT_SQL = (f"INSERT INTO review_task (task_type, target_type, target_id, target_dept_owner, reason, payload_json)"
              f" VALUES ($1, $2, $3, $4, $5, $6::jsonb) RETURNING {ROW}")
# 최근 순 열쇠 커서: 커서가 없으면($4 NULL) 처음부터
MINE_SQL = (f"SELECT {ROW} FROM review_task WHERE task_type = ANY($1::text[]) AND target_type = $2"
            " AND payload_json->>'requested_by' = $3 AND ($4::timestamptz IS NULL OR (created_at, task_id) < ($4, $5::uuid))"
            " ORDER BY created_at DESC, task_id DESC LIMIT $6")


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
    """(작업 종류, 대상 ID, 내용, 경고). 있는 개념의 before 는 요청 때 값(승인 때 다르면 409). DB 없이 할 수 있는 검사(등급 짝 ·
    빈 수정 값)는 여기서, 부서 존재 · 표기 충돌은 승인 때 용어 사전 서비스가."""
    dept = edit.ctx.dept_code
    if isinstance(body, CreateChange):
        if "related_doc_ids" in body.values.model_fields_set:  # 다른 부서 B급 문서를 단 개념이 승인으로 생기지 않게
            raise invalid("related_doc_ids", "관련 문서는 요청하지 않습니다(승인 뒤 관리자가 용어 사전 수정으로 붙임).")
        values = ontology_admin.create_fields(edit.policy, body.values) | {"dept_owner": dept}
        values["description"], warnings = _pii("description", values["description"], edit.pii_block)
        values["allowed_depts"] = _acl(values["security_level"], values.get("allowed_depts"), set(values))
        _check_own_acl(values["security_level"], values["allowed_depts"], dept)
        return NEW_TASK, candidate_key(values["canonical_term"]), {"op": "create", "values": values}, warnings
    concept = await _own_concept(conn, edit, body.concept_id)
    if body.op == "revoke":
        return CONCEPT_TASK, body.concept_id, {"op": "revoke", "before": {"status": concept["status"]}}, []
    values = cleaned(body.values.model_dump(exclude_unset=True))
    warnings = []
    if "description" in values:
        values["description"], warnings = _pii("description", values["description"], edit.pii_block)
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
    return CandidateResponse(**_shown(_candidate(row)), warnings=[*dict.fromkeys(warnings + more)], trace_id=edit.trace_id)


async def mine(pool, query: MineQuery, ctx, trace_id: str) -> MineResponse:
    after = page_key(query.cursor, query.page()) or (None, None)
    async with pool.acquire() as conn:
        rows = await conn.fetch(MINE_SQL, list(TASK_TYPES), TARGET_TYPE, str(ctx.user_id), *after, query.limit + 1)
    page, cursor = next_page(query, [_candidate(r) for r in rows])
    return MineResponse(requests=[Candidate(**_shown(r)) for r in page], next_cursor=cursor, trace_id=trace_id)


async def concepts(pool, ctx, trace_id: str) -> RequestableConceptList:
    async with pool.acquire() as conn:
        rows = await _concepts(conn, ctx, _own_sql(ctx.dept_code))
    return RequestableConceptList(concepts=[RequestableConcept(**r) for r in rows], trace_id=trace_id)
