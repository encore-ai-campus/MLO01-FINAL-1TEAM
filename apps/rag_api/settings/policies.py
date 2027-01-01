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
from rag_api.settings import index_profile, models, policy_names
from rag_api.settings.account_lock import current_actor, lock_accounts
from rag_api.settings.pipe_sync import sync_pipe
from rag_api.settings.policy_names import PERMISSION_KEYS
from rag_api.settings.snapshot import refresh_app_snapshot
from rag_api.shared.reasons import check_reason
from rag_shared import audit
from rag_shared.account_state import lock_auto_classify, usable
from rag_shared.policy.features import FEATURES, Features
from rag_shared.policy.who import has_role
from rag_shared.policy_settings import (DEFAULTS, KEYS, MOVED, MOVED_TO, PIPE_KEYS, STORED_SQL, parse_setting,
                                        parse_stored, read_features, read_policy, stored_keys, stored_row)
from rag_shared.policy_settings.input_pii_policy import InputPiiPolicy
from rag_shared.policy_settings.roles import RolesPolicy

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


_WITH_EXTRA_SQL = f"SELECT u.role, u.dept_code, u.extra_depts FROM user_account u WHERE cardinality(u.extra_depts) > 0 AND {usable('u')}"
_ADD_ROLES_SQL = "INSERT INTO account_role (role_id) SELECT unnest($1::text[]) ON CONFLICT DO NOTHING"  # 이름은 지우지 않음: 계정이 가리킴


def jobs(mine: Features) -> frozenset[str]:
    """이 사람이 하는 일: A급이 걸린 일(`RolesPolicy.abilities`)과 관리 화면의 일."""
    return mine.granted.who.can | {feature for feature in FEATURES if mine.may(feature)}


def may_edit(ctx: AuthContext, can: Collection[str], key: str) -> bool:
    """이 설정을 고칠 수 있는지. `can` 은 그 사람이 하는 일(`jobs`). 옮긴 옛 이름도 새 이름의 권한으로 보고, 모르는 이름은 `edit_settings` 를 받은 사람에게 지나가 뒤에서 404."""
    target = MOVED_TO.get(key, key)
    if target == "roles":  # A급이 열리는 자리
        return has_role(ctx)
    return ("edit_permissions" if target in PERMISSION_KEYS else "edit_settings") in can


def shown_keys(can: Collection[str]) -> list[str]:
    """조회에 보일 설정: 받은 일들의 합. 권한 설정을 고치는 사람에게는 역할도(규칙에 적을 이름)."""
    return [key for key in KEYS if ("edit_permissions" if key in (*PERMISSION_KEYS, "roles") else "edit_settings") in can]


def not_editable() -> ApiError:
    return ApiError(403, "ROLE_REQUIRED", "이 설정을 고칠 권한이 필요합니다.")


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


def _sent_field(value: dict, error: dict) -> str:
    """검사 오류가 가리키는 칸(`value.rules.0.scope`). 검사기가 끼워 넣는 갈래 이름(`literal[...]`)은 보낸 값에 없어 뺌."""
    parts, at = ["value"], value
    for part in error["loc"]:
        try:
            at = at[part]
        except (KeyError, IndexError, TypeError):
            continue
        parts.append(str(part))
    missing = [str(error["loc"][-1])] if error["type"] == "missing" else []  # 빠진 항목도 보낸 값에 없음
    return ".".join(parts + missing)


def _validated(key: str, value: dict) -> dict:
    if key in MOVED_TO:
        raise _conflict("SETTING_MOVED", f"이 설정은 {MOVED_TO[key]} 로 옮겼습니다. 그 설정을 조회해 고쳐 주세요.", moved_to=MOVED_TO[key])
    if key not in KEYS:
        raise ApiError(404, "NOT_FOUND", "고칠 수 있는 정책 설정 키가 아닙니다.")
    try:
        parsed = parse_setting(key, value)
    except ValidationError as e:
        first = e.errors()[0]
        field = _sent_field(value, first)
        raise ApiError(422, "VALIDATION_FAILED", f"{field}: {first['msg']}", {"field": field}) from None
    return parsed.model_dump(mode="json")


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


async def _jobs_now(conn, actor: AuthContext, key: str) -> frozenset[str]:
    """줄을 선 뒤의 `jobs`. 권한 설정과 역할을 저장할 때는 관리 화면의 권한을 읽지 않음: 그 값이 틀렸을 때 고치는 길이라 막히면 안 됨."""
    if key in (*PERMISSION_KEYS, "roles"):
        return (await read_policy(conn, "roles")).abilities(actor)
    return jobs(await read_features(conn, actor))


async def _prepare(conn, key: str, after: dict, ctx: AuthContext) -> None:
    """역할 이름이 든 설정은 줄을 선 뒤에 봄: 저장하는 사람의 지금 역할, 값에 적은 부서와 역할, 빼려는 역할을 쓰는 곳. 새 역할은 이름 표에 더함."""
    if key in policy_names.NAMES_ROLES:
        await lock_accounts(conn)
        actor = await current_actor(conn, ctx)
        if actor is None or not may_edit(actor, await _jobs_now(conn, actor, key), key):
            raise not_editable()
    elif key == "auto_classify":
        await lock_accounts(conn)
    if key == "auto_classify":
        await lock_auto_classify(conn)
    await policy_names.check_depts(conn, key, after)
    await policy_names.check_roles(conn, key, after)
    await models.check_saved(conn, key, after)
    await index_profile.check_saved(conn, key, after)
    if key == "roles":  # 저장이 뒤에서 막히면 함께 되돌아감
        await conn.execute(_ADD_ROLES_SQL, [name.lower() for name in after["roles"]])


async def _opened_by_extra(conn, before: dict, after: dict) -> int:
    """이 `roles` 저장으로 겸직 부서의 A급이 새로 열리는, 지금 쓸 수 있는 사람의 수: 남이 준 겸직이 모르는 사이에 A급까지 열지 않게 알림."""
    new = parse_setting("roles", after)
    try:
        old = parse_setting("roles", before)
    except ValueError:  # DB 를 직접 고쳐 틀린 옛 값: 고치는 저장을 막지 않고, 열리는 사람을 모두 셈
        old = RolesPolicy.model_construct(roles={})
    people = [(row["role"].upper(), row["dept_code"], row["extra_depts"]) for row in await conn.fetch(_WITH_EXTRA_SQL)]
    return sum(bool(new.opened_by_extra(*person) - old.opened_by_extra(*person)) for person in people)


async def update_policy(app, key: str, body: PolicyUpdateRequest, ctx: AuthContext, trace_id: str, *,
                        ip: str | None, pii_policy: InputPiiPolicy) -> PolicyUpdateResponse:
    after = _validated(key, body.value)
    masked_reason, _ = check_reason(body.reason, pii_policy)
    async with app.state.pool.acquire() as conn:
        async with conn.transaction():
            await _prepare(conn, key, after, ctx)
            before_version, after_version, before = await _write(conn, key, body, after, ctx)
            opened = await _opened_by_extra(conn, before, after) if key == "roles" else 0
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
    saved = PolicyUpdateResponse(key=key, value=after, version=after_version, sync_details=details)
    warnings = [*(models.not_used(app.state, key) if in_use else []), *([f"WARN:EXTRA_A_OPENED:{opened}"] if opened else [])]
    if warnings:
        saved.warnings = warnings
    return saved
