"""지키는 규칙(①, `policy_config.md` §2 ① · 정책 설정화 계획 0절 · 4.2): 규칙의 값과 판정(APP · PIPE 공용).

설정(`system_setting`)으로 넓히지 못하는 값이라 코드에 고정한다. A급 보호는 `protection`, 그 조건의 SQL 은 `protection_sql` 만 낸다.
"""
from collections.abc import Mapping
from typing import Any

from rag_shared.policy.protection import ADMIN, GRADE_A, denial_reason  # noqa: F401 (바깥에서 rag_shared.policy 로 가져감)
from rag_shared.source_check import SECURITY_LEVELS, _dept_list, _grade_fits_depts, _one_of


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
