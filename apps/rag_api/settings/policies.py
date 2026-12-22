"""정책 설정 조회 · 고치기(정책 설정화 계획 0.3). 받는 키는 등록부(`rag_shared.policy_settings.KEYS`)뿐.

판 맞추기는 팩 전환 꼴(행 `FOR UPDATE` 뒤 비교, 행이 없으면 판 0 → INSERT … ON CONFLICT DO NOTHING). 같은 트랜잭션에
`policy_update` 한 줄(이벤트 로그 하나). 커밋 뒤 APP 스냅샷을 바꾸고(실패해도 200, `sync_details.app`), PIPE 가 읽는 키는
팩 전환과 같은 `sync_pipe(reload)`.
"""
import json
from collections.abc import Collection

from pydantic import ValidationError

from rag_api.auth.context import AuthContext
from rag_api.contracts.common import ApiError
from rag_api.contracts.policies import (PolicyItem, PolicyListResponse, PolicySyncDetails, PolicyUpdateRequest,
                                        PolicyUpdateResponse)
from rag_api.documents.admin.common import _conflict
from rag_api.settings.pipe_sync import sync_pipe
from rag_api.settings.snapshot import refresh_app_snapshot
from rag_api.shared.reasons import check_reason
from rag_shared import audit
from rag_shared.errors import CheckFailed
from rag_shared.limit_settings import request_limit
from rag_shared.policy_settings import DEFAULTS, KEYS, PIPE_KEYS, parse_setting

_LIST_SQL = "SELECT setting_key, setting_value::text AS val, version FROM system_setting WHERE setting_key = ANY($1::text[])"
_LOCK_SQL = "SELECT setting_value::text AS val, version FROM system_setting WHERE setting_key = $1 FOR UPDATE"
_INSERT_SQL = """
INSERT INTO system_setting (setting_key, setting_value, updated_by)
VALUES ($1, $2::jsonb, $3)
ON CONFLICT (setting_key) DO NOTHING
RETURNING version
"""
_UPDATE_SQL = """
UPDATE system_setting
SET setting_value = $2::jsonb, version = version + 1, updated_by = $3
WHERE setting_key = $1
RETURNING version
"""


def _mismatch() -> ApiError:
    return _conflict("VERSION_MISMATCH", "다른 관리자가 먼저 바꿨습니다. 다시 조회한 판으로 보내 주세요.")


async def list_policies(pool, snapshot) -> PolicyListResponse:
    """`snapshot` 은 이 요청에 고정한 APP 스냅샷(지금 쓰는 값 · 판). 한 키의 DB 값이 틀려도 목록은 나옴."""
    rows = {r["setting_key"]: r for r in await pool.fetch(_LIST_SQL, list(KEYS))}
    return PolicyListResponse(items=[_item(key, rows.get(key), snapshot) for key in KEYS])


def _item(key: str, row, snapshot) -> PolicyItem:
    """DB 값이 검증을 통과하지 못하면(실행 중 DB 를 직접 고침) `is_valid: false` · 값은 지금 쓰는 값 · 판은 DB 판(그 판으로 고침)."""
    applied = snapshot.policy_versions.get(key, 0) if snapshot is not None else 0
    if row is None:
        return PolicyItem(key=key, value=DEFAULTS[key].model_dump(mode="json"), version=0, is_default=True,
                          is_valid=True, applied_version=applied)
    try:
        parse_setting(key, row["val"])
        value, valid = json.loads(row["val"]), True
    except ValueError:
        value, valid = (getattr(snapshot, key) if snapshot is not None else DEFAULTS[key]).model_dump(mode="json"), False
    return PolicyItem(key=key, value=value, version=int(row["version"]), is_default=False, is_valid=valid,
                      applied_version=applied)


def _validated(key: str, value: dict) -> dict:
    if key not in KEYS:
        raise ApiError(404, "NOT_FOUND", "고칠 수 있는 정책 설정 키가 아닙니다.")
    try:
        parsed = parse_setting(key, value)
    except ValidationError as e:
        first = e.errors()[0]
        field = ".".join(["value", *map(str, first["loc"])])
        raise ApiError(422, "VALIDATION_FAILED", f"{field}: {first['msg']}", {"field": field}) from None
    if key == "document_workflow_policy":
        _refuse_unapplied_review_scope(parsed, DEFAULTS[key])
    return parsed.model_dump(mode="json")


# shortcut: 문서 관리 범위 SQL(documents/admin/common.py) · 의존성(deps.py)이 기본 검수 역할을 이름으로 갈라 그 범위 변경 · 빼기가 안 먹어 거부함, 회사별 규칙 조립 2단계에서 없앰
def _refuse_unapplied_review_scope(policy, default) -> None:
    for role, base in default.review.roles.items():
        rule = policy.review.roles.get(role)
        if rule is None or rule.scope != base.scope:
            field = f"value.review.roles.{role}" + ("" if rule is None else ".scope")
            raise ApiError(422, "VALIDATION_FAILED", f"{field}: 이 역할은 검수에서 빼거나 범위를 바꿀 수 없습니다"
                           "(문서 관리 화면에 아직 적용되지 않음). 문서 종류와 승인 · 반려 여부는 바꿀 수 있습니다.",
                           {"field": field})


async def _write(conn, key: str, body: PolicyUpdateRequest, after: dict, ctx: AuthContext) -> tuple[int, int, object]:
    """행을 잠그고 판을 맞춰 씀. (전 판, 후 판, 전 값)."""
    payload = json.dumps(after, ensure_ascii=False)
    row = await conn.fetchrow(_LOCK_SQL, key)
    if row is None:
        if body.version != 0:
            raise _mismatch()
        after_version = await conn.fetchval(_INSERT_SQL, key, payload, ctx.user_id)
        if after_version is None:  # 같은 때 다른 요청이 먼저 넣음: 이제 판 ≥ 1 이라 0 과 다름
            raise _mismatch()
        return 0, int(after_version), DEFAULTS[key].model_dump(mode="json")
    if int(row["version"]) != body.version:
        raise _mismatch()
    after_version = await conn.fetchval(_UPDATE_SQL, key, payload, ctx.user_id)
    return int(row["version"]), int(after_version), json.loads(row["val"])


async def update_policy(app, key: str, body: PolicyUpdateRequest, ctx: AuthContext, trace_id: str, *,
                        ip: str | None, pii_block: Collection[str]) -> PolicyUpdateResponse:
    if request_limit("reason_max_chars", required=False) is None:
        raise ApiError(503, "SERVICE_UNAVAILABLE", "사유 입력 한도 설정을 확인하지 못했습니다.") from CheckFailed(
            "api_limits.request.reason_max_chars 설정이 없음")
    after = _validated(key, body.value)
    masked_reason, _ = check_reason(body.reason, pii_block)
    async with app.state.pool.acquire() as conn:
        async with conn.transaction():
            before_version, after_version, before = await _write(conn, key, body, after, ctx)
            await audit.record_new_action(conn, "policy_update", ctx.user_id, {
                "key": key, "before_version": before_version, "after_version": after_version,
                "before": before, "after": after, "reason": masked_reason, "trace_id": trace_id,
            }, ip)
        refreshed = await refresh_app_snapshot(app, conn)  # 실패해도 커밋된 저장은 200, 반영은 app: stale
    # 갱신이 실패하면 판이 되감긴 뒤의 옛 큰 판일 수 있어 판만 보지 않음
    in_use = refreshed and app.state.settings_snapshot.policy_versions.get(key, 0) >= after_version
    pipe_state = None
    if key in PIPE_KEYS:  # 워커는 다음 작업부터 읽어 이 확인에 넣지 않음
        pipe_state = await sync_pipe(getattr(app.state, "pipe_sync_client", None), "reload", after_version, key)
    details = PolicySyncDetails(app="synced" if in_use else "stale", pipe=pipe_state)
    return PolicyUpdateResponse(key=key, value=after, version=after_version, sync_details=details)
