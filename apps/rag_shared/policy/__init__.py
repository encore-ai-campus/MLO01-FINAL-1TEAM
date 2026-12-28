"""지키는 규칙(①, `policy_config.md` §2 ① · 정책 설정화 계획 0절 · 4.2): 규칙의 값과 파이썬 판정만 둔다(APP · PIPE 공용).

설정(`system_setting`)으로 넓히지 못하는 값이라 코드에 고정한다. SQL 은 내지 않는다 — SQL 을 만드는 자리가 이 값으로 조립한다.
"""
from collections.abc import Mapping
from typing import Any, Literal

from rag_shared.source_check import SECURITY_LEVELS, _dept_list, _grade_fits_depts, _one_of

GRADE_A = "A"
# 정책 편집 · 감사 조회 · 사전 편집 역할의 상한, 신고 검수 `scope: all` 을 받는 역할(행 거르기 전, 계획 1.2)
ADMIN = "ADMIN"


def denial_reason(level: Any) -> Literal["grade_a_denied", "dept_forbidden"]:
    """`acl_denied` 감사의 거부 사유: 막은 쪽 등급이 A 면 `grade_a_denied`, 아니면 `dept_forbidden`(열람 범위 밖)."""
    return "grade_a_denied" if level == GRADE_A else "dept_forbidden"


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
