"""지키는 규칙(①, `policy_config.md` §2 ① · 정책 설정화 계획 0절 · 4.2): 규칙의 값과 판정(APP · PIPE 공용).

설정(`system_setting`)으로 넓히지 못하는 값이라 코드에 고정한다. A급 보호는 `protection`, 그 조건의 SQL 은 `protection_sql` 만 낸다.
"""
from collections.abc import Mapping
from typing import Any

from rag_shared.policy.protection import ADMIN, GRADE_A, can_be_discoverable, denial_reason  # noqa: F401 (바깥에서 rag_shared.policy 로 가져감)
from rag_shared.source_check import SECURITY_LEVELS, _dept_list, _grade_fits_depts, _one_of

ACCESS_KEYS = ("security_level", "allowed_depts", "is_discoverable")


def approval_scope_fits(doc: Mapping[str, Any], head: Mapping[str, Any]) -> bool:
    """승인하면 게시될 문서 현행 열람 값이 대기 판 머리말이 허용한 범위 안인지. 값이 없거나 읽을 수 없으면 거짓(닫힘).

    등급은 D > C > B > A(B 는 모든 ADMIN, A 는 허용 부서 ADMIN 만), 부서는 집합으로 견줌(순서 무시)."""
    pending, published = head.get("allowed_depts"), doc.get("allowed_depts")
    if not (_dept_list(pending) and _dept_list(published)):
        return False
    level, current = head.get("security_level"), doc.get("security_level")
    if not (_one_of(level, SECURITY_LEVELS) and _one_of(current, SECURITY_LEVELS)):
        return False
    if not (_grade_fits_depts(level, pending) and _grade_fits_depts(current, published)):
        return False
    if level == "D":
        return True
    if level == "C":
        return current != "D"
    return current in (GRADE_A, level) and set(published).issubset(pending)


def version_scope(head: Mapping[str, Any]) -> tuple[str, list[str]] | None:
    """판 머리말이 허용한 (등급, 부서). 하나라도 없거나 읽을 수 없거나 짝이 맞지 않으면 None: 그 판은 되돌리지 않음."""
    level, depts = head.get("security_level"), head.get("allowed_depts")
    readable = _one_of(level, SECURITY_LEVELS) and _dept_list(depts)
    return (level, depts) if readable and _grade_fits_depts(level, depts) else None


def _shared_depts(now: list[str], then: list[str]) -> list[str]:
    """두 부서 목록에 모두 드는 부서. PUBLIC 은 모두를, ALL_EMP 는 PUBLIC 을 뺀 모두를 품음."""
    for whole in ("PUBLIC", "ALL_EMP"):
        if whole in now:
            return list(dict.fromkeys(then))
        if whole in then:
            return now
    return [dept for dept in now if dept in then]


def narrower_access(doc: Mapping[str, Any], head: Mapping[str, Any]) -> dict[str, Any] | None:
    """되돌리기 · 되살리기 뒤 문서의 열람 값(`ACCESS_KEYS`): 문서의 지금 값과 그 판 머리말 가운데 더 좁은 쪽이라 넓어지지 않음.

    등급은 더 엄한 쪽(A < B < C < D), 부서는 겹치는 부서. 겹치는 부서가 없거나 머리말을 읽을 수 없으면 None(되돌리지 않음).
    DB 함수 `fn_narrow_document_access`(증분 20261226_03)가 같은 뜻으로 다시 막음."""
    scope = version_scope(head)
    depts = _shared_depts(list(doc["allowed_depts"]), scope[1]) if scope else []
    if not depts:
        return None
    level = min(doc["security_level"], scope[0])
    return {"security_level": level, "allowed_depts": depts, "is_discoverable": doc["is_discoverable"] and can_be_discoverable(level)}
