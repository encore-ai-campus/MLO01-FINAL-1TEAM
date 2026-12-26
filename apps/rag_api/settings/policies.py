"""정책 설정 조회 · 고치기(정책 설정화 계획 0.3). 받는 키는 등록부(`rag_shared.policy_settings.KEYS`)뿐이고, 옮긴 키의 옛 이름은 새 이름을 알려 주며 거부.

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
from rag_shared.policy import ADMIN
from rag_shared.policy.document_view import Reader
from rag_shared.policy.who import has_role
from rag_shared.policy_settings import DEFAULTS, KEYS, MOVED, MOVED_TO, PIPE_KEYS, STORED_SQL, parse_setting, parse_stored, stored_keys, stored_row
from rag_shared.policy_settings.document_view_permissions import VIEW_WORDS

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
_NAMES_DEPTS = ("document_permissions", "upload_review_permissions", "document_view_permissions")  # 규칙에 부서 코드를 적는 설정


PERMISSION_KEYS = ("document_permissions", "upload_review_permissions", "document_view_permissions", "account_permissions")  # 누가 무엇을 할 수 있는지 정하는 설정


def may_edit(who: Reader, key: str) -> bool:
    """이 설정을 고칠 수 있는지. 모르는 이름은 시스템 관리자에게 지나가고 뒤에서 404."""
    if key == "roles":  # A급이 열리는 자리
        return has_role(who.ctx)
    return "edit_permissions" in who.can if key in PERMISSION_KEYS else has_role(who.ctx, (ADMIN,))


def shown_keys(who: Reader) -> list[str]:
    """조회에 보일 설정: 시스템 관리자와 전사 관리자는 모두, 권한 설정만 고치는 역할은 그 설정들과 역할(규칙에 적을 이름)."""
    if has_role(who.ctx, (ADMIN,)):
        return list(KEYS)
    return [key for key in KEYS if key in (*PERMISSION_KEYS, "roles")] if "edit_permissions" in who.can else []


def _mismatch() -> ApiError:
    return _conflict("VERSION_MISMATCH", "다른 관리자가 먼저 바꿨습니다. 다시 조회한 판으로 보내 주세요.")


async def list_policies(pool, snapshot, keys: Collection[str]) -> PolicyListResponse:
    """`keys` 는 이 사람에게 보일 설정(`shown_keys`), `snapshot` 은 이 요청에 고정한 APP 스냅샷(지금 쓰는 값 · 판). 한 키의 DB 값이 틀려도 목록은 나옴."""
    rows = {r["setting_key"]: r for r in await pool.fetch(STORED_SQL, stored_keys(keys))}
    return PolicyListResponse(items=[_item(key, rows, snapshot) for key in keys])


def _item(key: str, rows, snapshot) -> PolicyItem:
    """옛 행을 바꿔 읽는 키는 판 0(이 이름으로 저장한 적이 없음)이지만 `is_default: false`.
    DB 값이 검증을 통과하지 못하면(실행 중 DB 를 직접 고침) `is_valid: false` · 값은 지금 쓰는 값 · 판은 DB 판(그 판으로 고침)."""
    applied = snapshot.policy_versions.get(key, 0) if snapshot is not None else 0
    name = stored_row(key, rows)
    if name is None:
        return PolicyItem(key=key, value=DEFAULTS[key].model_dump(mode="json"), version=0, is_default=True,
                          is_valid=True, applied_version=applied)
    try:
        parsed = parse_stored(key, name, rows[name]["val"])
        value, valid = json.loads(rows[name]["val"]) if name == key else parsed.model_dump(mode="json"), True
    except ValueError:
        value, valid = (getattr(snapshot, key) if snapshot is not None else DEFAULTS[key]).model_dump(mode="json"), False
    return PolicyItem(key=key, value=value, version=int(rows[key]["version"]) if name == key else 0, is_default=False, is_valid=valid,
                      applied_version=applied)


def _validated(key: str, value: dict) -> dict:
    if key in MOVED_TO:
        raise _conflict("SETTING_MOVED", f"이 설정은 {MOVED_TO[key]} 로 옮겼습니다. 그 설정을 조회해 고쳐 주세요.", moved_to=MOVED_TO[key])
    if key not in KEYS:
        raise ApiError(404, "NOT_FOUND", "고칠 수 있는 정책 설정 키가 아닙니다.")
    try:
        parsed = parse_setting(key, value)
    except ValidationError as e:
        first = e.errors()[0]
        field = ".".join(["value", *map(str, first["loc"])])
        raise ApiError(422, "VALIDATION_FAILED", f"{field}: {first['msg']}", {"field": field}) from None
    return parsed.model_dump(mode="json")


def _named_depts(value: dict) -> list[tuple[str, str]]:
    """규칙과 금지에 적은 (부서 코드, 그 칸). `all` · `own_dept` 는 목록이 아니라 글자 하나, 보기 규칙의 목록에는 부서가 아닌 말(`VIEW_WORDS`)도 듦."""
    rows = [(f"value.{part}.{n}", row) for part in ("rules", "deny") for n, row in enumerate(value.get(part, ()))]
    fields = [field for at, row in rows for field in ((f"{at}.who.depts", row["who"]["depts"]), (f"{at}.scope", row.get("scope")))]
    named = [(code, field) for field, codes in fields if isinstance(codes, list) for code in codes if code != "*"]
    views = [(f"{at}.allowed_depts", row.get("allowed_depts")) for at, row in rows]
    return named + [(code, field) for field, codes in views if isinstance(codes, list) for code in codes if code not in VIEW_WORDS]


async def _check_depts_exist(conn, key: str, value: dict) -> None:
    """오타가 부서 코드로 저장되면 그 줄이 아무에게도 안 닿음. 폐지된 부서는 받음: 그 부서의 문서가 남아 있음."""
    named = _named_depts(value) if key in _NAMES_DEPTS else []
    rows = await conn.fetch("SELECT dept_code FROM department WHERE dept_code = ANY($1::text[])", [code for code, _ in named])
    known = {r["dept_code"] for r in rows}
    for code, field in named:
        if code not in known:
            raise ApiError(422, "VALIDATION_FAILED", f"{field}: '{code}' 은(는) 없는 부서 코드입니다.", {"field": field})


async def _before_first_save(conn, key: str) -> dict:
    """이 키를 처음 저장하기 전에 쓰던 값(감사의 `before`)."""
    row = await conn.fetchrow(_LOCK_SQL, MOVED[key].old_key) if key in MOVED else None
    if row is None:
        return DEFAULTS[key].model_dump(mode="json")
    try:
        return parse_stored(key, MOVED[key].old_key, row["val"]).model_dump(mode="json")
    except ValueError:  # DB 를 직접 고쳐 틀린 옛 값: 저장이 고치는 길이라 막지 않고 있던 글을 남김
        return json.loads(row["val"])


async def _write(conn, key: str, body: PolicyUpdateRequest, after: dict, ctx: AuthContext) -> tuple[int, int, object]:
    """행을 잠그고 판을 맞춰 씀. (전 판, 후 판, 전 값)."""
    payload = json.dumps(after, ensure_ascii=False)
    row = await conn.fetchrow(_LOCK_SQL, key)
    if row is None:
        if body.version != 0:
            raise _mismatch()
        before = await _before_first_save(conn, key)
        after_version = await conn.fetchval(_INSERT_SQL, key, payload, ctx.user_id)
        if after_version is None:  # 같은 때 다른 요청이 먼저 넣음: 이제 판 ≥ 1 이라 0 과 다름
            raise _mismatch()
        return 0, int(after_version), before
    if int(row["version"]) != body.version:
        raise _mismatch()
    after_version = await conn.fetchval(_UPDATE_SQL, key, payload, ctx.user_id)
    return int(row["version"]), int(after_version), json.loads(row["val"])


async def update_policy(app, key: str, body: PolicyUpdateRequest, ctx: AuthContext, trace_id: str, *,
                        ip: str | None, pii_block: Collection[str]) -> PolicyUpdateResponse:
    after = _validated(key, body.value)
    masked_reason, _ = check_reason(body.reason, pii_block)
    async with app.state.pool.acquire() as conn:
        async with conn.transaction():
            await _check_depts_exist(conn, key, after)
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
