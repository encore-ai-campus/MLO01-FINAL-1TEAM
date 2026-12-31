"""OJT 추천 질문 조회 · 수정(설정 API 구현 계획 v0.5 4절 B·C · 명세 v0.5 2.1~2.3)."""
import json
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

from rag_api.auth.context import AuthContext
from rag_api.contracts.common import ApiError
from rag_api.contracts.ojt import (DepartmentOjtQuestions, ManagedOjtQuestionsResponse, OjtQuestionsResponse,
                                   OjtQuestionsUpdateRequest)
from rag_api.settings.departments import sanitize_questions
from rag_api.settings.snapshot import AppSettingsSnapshot, refresh_app_snapshot
from rag_shared import audit
from rag_shared.errors import CheckFailed
from rag_shared.policy_settings.request_limits import RequestLimitsPolicy
from rag_shared.rate_limits import user_profile


_MANAGED_DEPTS_SQL = """
SELECT dept_code, ojt_questions_json::text AS val FROM department WHERE is_active AND ($1 OR dept_code = ANY($2::text[])) ORDER BY dept_code
"""
_PUBLIC_SQL = "SELECT setting_value::text FROM system_setting WHERE setting_key = 'public_ojt_questions'"
_DEPT_LOCK_SQL = "SELECT ojt_questions_json::text AS val FROM department WHERE dept_code = $1 AND is_active FOR UPDATE"
_DEPT_UPDATE_SQL = "UPDATE department SET ojt_questions_json = $2::jsonb WHERE dept_code = $1"
_PUBLIC_LOCK_SQL = "SELECT setting_value::text AS val, version FROM system_setting WHERE setting_key = 'public_ojt_questions' FOR UPDATE"
_PUBLIC_INSERT_SQL = """
INSERT INTO system_setting (setting_key, setting_value, version, updated_by)
VALUES ('public_ojt_questions', $1::jsonb, 1, $2)
ON CONFLICT (setting_key) DO NOTHING
RETURNING version
"""
_PUBLIC_UPDATE_SQL = """
UPDATE system_setting
SET setting_value = $1::jsonb, version = version + 1, updated_by = $2
WHERE setting_key = 'public_ojt_questions'
RETURNING version
"""


def _actor_unavailable() -> ApiError:
    return ApiError(503, "SERVICE_UNAVAILABLE", "요청자의 계정 정보를 확인하지 못했습니다.")


def validate_ojt_questions(
    raw_questions: Sequence[str],
    *,
    min_items: int,
    max_items: int,
    max_chars: int,
) -> list[str]:
    """부서 · 공개 OJT 추천 질문 수정 공용 입력 검증(명세 v0.5 2.2 · 2.3).

    순서:
    1. NUL 문자 거부
    2. 유니코드 NFC 정규화 및 앞뒤 공백 제거
    3. 빈 항목 거부(422)
    4. 질문 길이 상한 검사(422)
    5. 순서 유지 중복 제거
    6. 중복 제거 후 개수 범위 검사(422)
    """
    normalized: list[str] = []
    for idx, item in enumerate(raw_questions):
        if not isinstance(item, str):
            raise ApiError(422, "VALIDATION_FAILED", f"questions.{idx}: 문자열이어야 합니다.")
        if "\x00" in item:
            raise ApiError(422, "VALIDATION_FAILED", f"questions.{idx}: NUL 문자는 허용되지 않습니다.")
        cleaned = unicodedata.normalize("NFC", item).strip()
        if not cleaned:
            raise ApiError(422, "VALIDATION_FAILED", f"questions.{idx}: 빈 추천 질문은 저장할 수 없습니다.")
        if len(cleaned) > max_chars:
            raise ApiError(
                422,
                "VALIDATION_FAILED",
                f"questions.{idx}: 추천 질문은 최대 {max_chars}자까지 입력할 수 있습니다.",
            )
        normalized.append(cleaned)
    deduped = list(dict.fromkeys(normalized))
    if not (min_items <= len(deduped) <= max_items):
        raise ApiError(
            422,
            "VALIDATION_FAILED",
            f"중복을 제외한 추천 질문 수는 {min_items}~{max_items}개여야 합니다.",
        )
    return deduped


async def _write_dept(conn, dept_code: str, payload: str) -> list:
    """활성 부서 행을 잠그고 씀. 전 값을 돌려줌(없는 · 폐지 부서는 404)."""
    before = await conn.fetchval(_DEPT_LOCK_SQL, dept_code)
    if before is None:
        raise ApiError(404, "NOT_FOUND", "해당 부서를 찾을 수 없습니다.")
    await conn.execute(_DEPT_UPDATE_SQL, dept_code, payload)
    return json.loads(before)


async def _write_public(conn, payload: str, ctx: AuthContext) -> tuple[int, int, list]:
    """행을 잠그고 씀. (전 판, 후 판, 전 값). 행이 없으면 판 0 · 빈 목록(스냅샷 기본값과 같음)."""
    row = await conn.fetchrow(_PUBLIC_LOCK_SQL)
    if row is None:
        inserted = await conn.fetchval(_PUBLIC_INSERT_SQL, payload, ctx.user_id)
        if inserted is not None:
            return 0, int(inserted), []
        row = await conn.fetchrow(_PUBLIC_LOCK_SQL)  # 같은 때 다른 요청이 먼저 넣음: 그 행을 잠그고 고침
    after_version = await conn.fetchval(_PUBLIC_UPDATE_SQL, payload, ctx.user_id)
    return int(row["version"]), int(after_version), json.loads(row["val"])


def resolve_actor(ctx: AuthContext) -> tuple[Literal["department", "public"], str | None]:
    """요청자의 OJT 대상(department · public)과 주 부서를 판정합니다. 컨텍스트가 불완전하면 503(원인 체이닝)."""
    if not isinstance(ctx, AuthContext):
        raise _actor_unavailable() from CheckFailed("인증 컨텍스트가 AuthContext 가 아님")
    if ctx.principal_type in ("anonymous", "system"):
        if any(v is not None for v in (ctx.user_id, ctx.status, ctx.role, ctx.dept_code)) or ctx.extra_depts:
            raise _actor_unavailable() from CheckFailed("비사용자 컨텍스트에 사용자 값이 있음")
        return "public", None
    if ctx.principal_type == "user" and isinstance(ctx.status, str):
        if ctx.status in ("PENDING", "REVISION_REQ", "REJECTED") and isinstance(ctx.user_id, UUID):
            return "public", None
        if (ctx.status == "ACTIVE" and user_profile(ctx) is not None
                and (ctx.dept_code is None
                     or (isinstance(ctx.dept_code, str) and bool(ctx.dept_code.strip()) and ctx.dept_code == ctx.dept_code.strip()))):
            return "department", ctx.dept_code
    raise _actor_unavailable() from CheckFailed("사용자 컨텍스트의 상태 · 역할 · 주 부서가 불완전함")


def questions_for(ctx: AuthContext, snapshot: AppSettingsSnapshot | None, trace_id: str) -> OjtQuestionsResponse:
    """스냅샷 단일 경로에서 승인 직원 부서 질문 또는 비로그인·승인 전·거절 공개 질문을 반환합니다."""
    audience, dept_code = resolve_actor(ctx)
    if audience == "public":
        if snapshot is None:
            raise ApiError(503, "SERVICE_UNAVAILABLE", "추천 질문 설정 정보를 확인하지 못했습니다.") from CheckFailed(
                "설정 스냅샷이 없음"
            )
        return OjtQuestionsResponse(
            audience="public",
            dept_code=None,
            questions=list(sanitize_questions(snapshot.public_ojt_questions)),
            trace_id=trace_id,
        )
    if dept_code is None:
        return OjtQuestionsResponse(audience="department", dept_code=None, questions=[], trace_id=trace_id)
    if snapshot is None or snapshot.qa_departments is None:
        raise ApiError(503, "SERVICE_UNAVAILABLE", "부서 추천 질문 정보를 확인하지 못했습니다.") from CheckFailed(
            "부서 추천 질문 스냅샷이 없음"
        )
    return OjtQuestionsResponse(
        audience="department",
        dept_code=dept_code,
        questions=list(sanitize_questions(snapshot.qa_departments.ojt_questions.get(dept_code))),
        trace_id=trace_id,
    )


async def managed_questions(pool, depts: Literal["all"] | tuple[str, ...], public: bool, trace_id: str) -> ManagedOjtQuestionsResponse:
    """요청자가 고칠 수 있는 추천 질문. 스냅샷은 저장 직후 옛 값일 수 있어 DB 에서 바로 읽음(옛 값을 보고 통째로 덮어쓰지 않게)."""
    async with pool.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
        rows = await conn.fetch(_MANAGED_DEPTS_SQL, depts == "all", [] if depts == "all" else list(depts))
        questions = list(sanitize_questions(await conn.fetchval(_PUBLIC_SQL))) if public else None
    departments = [DepartmentOjtQuestions(dept_code=r["dept_code"], questions=list(sanitize_questions(r["val"]))) for r in rows]
    return ManagedOjtQuestionsResponse(public=questions, departments=departments, trace_id=trace_id)


@dataclass(frozen=True)
class OjtEdit:
    """추천 질문 쓰기 요청 묶음. `limits` 는 요청에 고정한 스냅샷의 `request_limits`."""
    app: Any  # DB 연결, 저장 뒤 다시 읽을 설정 스냅샷
    ctx: AuthContext
    trace_id: str
    ip: str | None
    limits: RequestLimitsPolicy
    depts: Literal["all"] | tuple[str, ...] = ()  # 질문을 고칠 수 있는 부서


async def update_department_questions(edit: OjtEdit, dept_code: str, body: OjtQuestionsUpdateRequest) -> OjtQuestionsResponse:
    """부서 OJT 추천 질문 통째 덮어쓰기(명세 v0.5 2.2). 같은 트랜잭션에 이벤트 로그 `ojt_update` 한 줄(정책 설정화 계획 1.5)."""
    ctx, limits = edit.ctx, edit.limits
    if edit.depts != "all" and dept_code not in edit.depts:
        raise ApiError(404, "NOT_FOUND", "해당 부서를 찾을 수 없습니다.")
    cleaned = validate_ojt_questions(body.questions, min_items=0, max_items=limits.ojt_dept_questions_max,
                                     max_chars=limits.ojt_question_max_chars)
    payload = json.dumps(cleaned, ensure_ascii=False)
    async with edit.app.state.pool.acquire() as conn:
        async with conn.transaction():
            before = await _write_dept(conn, dept_code, payload)
            await audit.record_new_action(conn, "ojt_update", ctx.user_id, {
                "scope": "dept", "dept_code": dept_code, "before": before, "after": cleaned, "trace_id": edit.trace_id,
            }, edit.ip)
        await refresh_app_snapshot(edit.app, conn)
    return OjtQuestionsResponse(audience="department", dept_code=dept_code, questions=cleaned, trace_id=edit.trace_id)


async def update_public_questions(edit: OjtEdit, body: OjtQuestionsUpdateRequest) -> OjtQuestionsResponse:
    """공개 OJT 추천 질문(`system_setting('public_ojt_questions')`) 덮어쓰기(명세 v0.5 2.3). 같은 트랜잭션에 `ojt_update` 한 줄."""
    limits = edit.limits
    cleaned = validate_ojt_questions(body.questions, min_items=limits.ojt_public_questions_min,
                                     max_items=limits.ojt_public_questions_max, max_chars=limits.ojt_question_max_chars)
    payload = json.dumps(cleaned, ensure_ascii=False)
    async with edit.app.state.pool.acquire() as conn:
        async with conn.transaction():
            before_version, after_version, before = await _write_public(conn, payload, edit.ctx)
            await audit.record_new_action(conn, "ojt_update", edit.ctx.user_id, {
                "scope": "public", "before_version": before_version, "after_version": after_version,
                "before": before, "after": cleaned, "trace_id": edit.trace_id,
            }, edit.ip)
        await refresh_app_snapshot(edit.app, conn)
    return OjtQuestionsResponse(audience="public", dept_code=None, questions=cleaned, trace_id=edit.trace_id)
