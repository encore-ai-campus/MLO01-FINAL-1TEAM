"""문서의 열람 값(등급 · 허용 부서 · 존재 공개)과 판 머리말이 허용한 범위를 견주는 판정: 승인, 되돌리기 · 되살리기(APP · PIPE 공용)."""
from collections.abc import Mapping
from typing import Any
from uuid import UUID

from rag_shared.policy.protection import can_be_discoverable
from rag_shared.source_check import SECURITY_LEVELS, _dept_list, _grade_fits_depts, _one_of

ACCESS_KEYS = ("security_level", "allowed_depts", "is_discoverable")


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


def _narrower(now: tuple[str, list[str]], then: tuple[str, list[str]]) -> tuple[str, list[str]] | None:
    """두 (등급, 부서) 가운데 더 좁은 쪽: 등급은 더 엄한 쪽(A < B < C < D), 부서는 겹치는 부서. 겹치는 부서가 없으면 None."""
    depts = _shared_depts(now[1], then[1])
    return (min(now[0], then[0]), depts) if depts else None


def approval_scope_fits(doc: Mapping[str, Any], head: Mapping[str, Any]) -> bool:
    """승인하면 게시될 문서 현행 열람 값이 대기 판 머리말이 허용한 범위 안인지: 더 좁은 쪽이 문서 값 그대로(부서 순서 무시).
    값이 없거나 읽을 수 없으면 거짓(닫힘)."""
    now, then = version_scope(doc), version_scope(head)
    scope = _narrower(now, then) if now and then else None
    return scope is not None and (scope[0], set(scope[1])) == (now[0], set(now[1]))


def narrower_access(doc: Mapping[str, Any], head: Mapping[str, Any]) -> dict[str, Any] | None:
    """문서의 지금 열람 값과 판 머리말 가운데 더 좁은 쪽(`ACCESS_KEYS`). 넓어지지 않음.

    겹치는 부서가 없거나 머리말을 읽을 수 없으면 None(되돌리지 않음).
    DB 함수 `fn_access_within`(증분 20261226_03)이 같은 뜻으로 다시 막음."""
    then = version_scope(head)
    scope = _narrower((doc["security_level"], list(doc["allowed_depts"])), then) if then else None
    if scope is None:
        return None
    level, depts = scope
    return {"security_level": level, "allowed_depts": depts, "is_discoverable": doc["is_discoverable"] and can_be_discoverable(level)}


def keeps_access(kind: str, doc: Mapping[str, Any], version_id: UUID, head: Mapping[str, Any]) -> bool:
    """마지막으로 게시돼 있던 판을 되살리는지: 문서의 지금 열람 값은 그 판을 게시해 둔 채 정한 값이라 머리말의 등급 · 부서를 보지 않음.

    내려 둔 동안 열람 값을 넓히거나 부서를 옮기면 DB 트리거가 칸을 비워 다른 옛 판과 같아짐. 머리말이 통째로 없거나 깨진 판은 되살리지 않음."""
    if not head:
        return False
    return kind == "reactivate" and doc.get("last_published_version_id") == version_id


def restored_access(kind: str, doc: Mapping[str, Any], version_id: UUID, head: Mapping[str, Any]) -> dict[str, Any] | None:
    """되돌리기 · 되살리기 뒤 문서의 열람 값(`ACCESS_KEYS`). 정할 수 없으면 None(되돌리지 않음).

    APP 이 접수 때 알리고 PIPE 가 문서를 잠근 뒤 다시 정함: `doc` 은 그때그때 새로 읽은 행(`last_published_version_id` 포함)이어야 함."""
    if keeps_access(kind, doc, version_id, head):
        return {key: doc[key] for key in ACCESS_KEYS}
    return narrower_access(doc, head)
