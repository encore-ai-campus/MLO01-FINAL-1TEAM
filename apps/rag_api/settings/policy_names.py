"""설정 값에 적은 부서 코드와 역할 이름이 있는 것인지, 빼려는 역할을 쓰는 곳이 있는지. DB 의 CHECK 는 다른 표를 못 읽어 저장하는 쪽이 봄."""
from collections.abc import Iterable, Iterator, Mapping
from typing import Any

from rag_api.contracts.common import ApiError
from rag_api.documents.admin.common import _conflict
from rag_shared.account_state import kept_grant
from rag_shared.policy.who import ANY
from rag_shared.policy_settings import KEYS, read_policy
from rag_shared.policy_settings.document_view_permissions import VIEW_WORDS
from rag_shared.policy_settings.roles import GRADE_A_WORDS, RolesPolicy

PERMISSION_KEYS = tuple(key for key in KEYS if key.endswith("_permissions"))  # 규칙에 "누가"를 적는 설정. 이름으로 골라 새 권한 설정도 저절로 듦
_NAMES_DEPTS = (*PERMISSION_KEYS, "roles", "answer_texts", "auto_classify")
_WRITES_ROLES = (*PERMISSION_KEYS, "ontology_policy")  # 역할 이름을 가리키는 설정
NAMES_ROLES = (*_WRITES_ROLES, "roles")
_IN_USE_SQL = """
SELECT upper(role) AS role, count(*) AS accounts FROM user_account
WHERE status <> 'inactive' AND upper(role) <> ALL($1::text[]) GROUP BY role
"""
# 보류한 문서를 볼 수 있게 되는 사람: 소속 · 겸직 · 살아 있는 한시 열람이 그 부서인 계정
_HOLDS_PEOPLE_SQL = f"""
SELECT EXISTS (SELECT FROM user_account WHERE status <> 'inactive' AND (dept_code = $1 OR $1 = ANY(extra_depts)))
    OR EXISTS (SELECT FROM user_dept_grant g WHERE g.dept_code = $1 AND {kept_grant('g')})
"""
Named = Iterator[tuple[str, str]]  # (적은 이름, 그 칸)


def _refused(field: str, message: str) -> ApiError:
    return ApiError(422, "VALIDATION_FAILED", f"{field}: {message}", {"field": field})


def _lines(value: Mapping[str, Any]) -> list[tuple[str, dict]]:
    """규칙과 금지의 줄."""
    return [(f"value.{part}.{n}", row) for part in ("rules", "deny") for n, row in enumerate(value.get(part, ()))]


def _listed(field: str, names: Any, words: Iterable[str] = ANY) -> Named:
    """목록에 적은 이름. `all` · `own_dept` 처럼 목록이 아니라 글자 하나인 것과, 목록 안의 이름이 아닌 말(`words`)은 뺌."""
    return ((name, field) for name in (names if isinstance(names, list) else ()) if name not in words)


def _named_depts(value: Mapping[str, Any]) -> Named:
    for at, row in _lines(value):
        yield from _listed(f"{at}.who.depts", row["who"]["depts"])
        yield from _listed(f"{at}.scope", row.get("scope"))
        yield from _listed(f"{at}.allowed_depts", row.get("allowed_depts"), VIEW_WORDS)
    for name, role in value.get("roles", {}).items():
        yield from _listed(f"value.roles.{name}.grade_a", role.get("grade_a"), GRADE_A_WORDS)
    yield from _listed("value.legal_disclaimer.depts", value.get("legal_disclaimer", {}).get("depts"))
    yield from _listed("value.sensitive_depts", value.get("sensitive_depts"))
    if "hold_dept" in value:
        yield value["hold_dept"], "value.hold_dept"


def _named_roles(value: Mapping[str, Any]) -> Named:
    """규칙의 "누가"와 `account_permissions` 의 역할, `ontology_policy` 의 역할 목록."""
    for at, row in _lines(value):
        yield from _listed(f"{at}.who.roles", row["who"]["roles"])
        yield from _listed(f"{at}.roles", row.get("roles"))
    for feature, setting in value.items():
        if isinstance(setting, dict) and "roles" in setting:
            yield from _listed(f"value.{feature}.roles", setting["roles"])


async def check_depts(conn, key: str, value: Mapping[str, Any]) -> None:
    """오타가 부서 코드로 저장되면 그 줄이 아무에게도 안 닿음. 폐지된 부서는 받음: 그 부서의 문서가 남아 있음(보류한 문서를 둘 부서만은 켜져 있어야 함)."""
    named = list(_named_depts(value)) if key in _NAMES_DEPTS else []
    rows = await conn.fetch("SELECT dept_code FROM department WHERE dept_code = ANY($1::text[])", [code for code, _ in named])
    known = {r["dept_code"] for r in rows}
    for code, field in named:
        if code not in known:
            raise _refused(field, f"'{code}' 은(는) 없는 부서 코드입니다.")
    if key == "auto_classify" and not await conn.fetchval("SELECT is_active FROM department WHERE dept_code = $1 FOR SHARE", value["hold_dept"]):
        raise _refused("value.hold_dept", "끈 부서입니다. 이관이 멈추므로 켜져 있는 부서를 고릅니다.")
    if key == "auto_classify" and await conn.fetchval(_HOLDS_PEOPLE_SQL, value["hold_dept"]):
        raise _refused("value.hold_dept", "직원이 있는 부서입니다. 보류한 문서가 그 직원들에게 보이므로 직원이 없는 부서를 고릅니다.")


async def check_roles(conn, key: str, value: Mapping[str, Any]) -> None:
    """`account_lock.lock_accounts` 를 잡은 뒤에 부름: 저장과 임명이 서로의 앞 값을 보고 지나가지 않게."""
    if key == "roles":
        await _check_removed_roles(conn, value["roles"].keys())
    elif key in _WRITES_ROLES:
        _check_written_roles(key, value, await read_policy(conn, "roles"))


def _check_written_roles(key: str, value: Mapping[str, Any], roles: RolesPolicy) -> None:
    """없는 역할을 적은 금지 줄은 조용히 풀린 것과 같음."""
    for name, field in _named_roles(value):
        if name not in roles.roles:
            raise _refused(field, f"'{name}' 은(는) 없는 역할입니다.")
        given = key == "account_permissions" and not field.endswith(".who.roles")  # 주고 거둘 역할의 칸
        if given and roles.opens_other_depts(name):
            raise _refused(field, f"'{name}' 은(는) 다른 부서 A급이 열리는 역할이라 전사 관리자만 주고 거둡니다.")


async def _check_removed_roles(conn, kept: Iterable[str]) -> None:
    """퇴사하지 않은 계정이 쓰거나 설정이 가리키는 역할은 빼지 못함: 허용 줄은 닫히지만 금지 줄은 조용히 풀림."""
    kept = list(kept)
    used = {row["role"]: {"role": row["role"], "accounts": row["accounts"], "settings": []} for row in await conn.fetch(_IN_USE_SQL, kept)}
    for key in _WRITES_ROLES:
        named = {name for name, _ in _named_roles((await read_policy(conn, key)).model_dump(mode="json"))}
        for name in named - set(kept):
            used.setdefault(name, {"role": name, "accounts": 0, "settings": []})["settings"].append(key)
    if used:
        found = [used[name] for name in sorted(used)]
        raise _conflict("ROLE_IN_USE", "계정이나 다른 설정이 쓰는 역할은 뺄 수 없습니다: " + ", ".join(item["role"] for item in found), roles=found)
