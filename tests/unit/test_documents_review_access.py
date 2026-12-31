"""검수 화면 권한 `_review_access`(변경점 · 반려 · 승인): 문서의 지금 열람 값과 대상 판 머리말 열람 값 둘 다로 판정."""
from datetime import UTC, datetime
from uuid import UUID

import pytest

from readers import default_reader
from rag_api.documents.admin.access import _review_access
from rag_api.documents.service import HEAD_CHARS
from rag_shared.auth_context import AuthContext


def _ctx(role, dept, extra=()):
    return AuthContext(principal_type="user", user_id=UUID(int=1), status="ACTIVE", role=role, dept_code=dept,
                       extra_depts=tuple(extra), active_pack="it_service", snapshot_at=datetime(2026, 12, 14, tzinfo=UTC))


def _head(*lines):
    return "---\n" + "\n".join(lines) + "\n---\n# 본문\n"


C_DOC = {"security_level": "C", "allowed_depts": ["ALL_EMP"]}
B_DOC, B_HR_DOC = ({"security_level": "B", "allowed_depts": [dept]} for dept in ("FIN", "HR"))
A_HR_DOC = {"security_level": "A", "allowed_depts": ["HR"]}
A_FIN_DOC = {"security_level": "A", "allowed_depts": ["FIN"]}
C_HEAD = _head("security_level: C", "allowed_depts: [ALL_EMP]")
A_HR_HEAD = _head("security_level: A", "allowed_depts: [HR]")
A_FIN_HEAD = _head("security_level: A", "allowed_depts: [FIN]")
UNREADABLE = {
    "none": "# 머리말 없음\n",
    "cut": "---\nsecurity_level: C\nnote: " + "x" * HEAD_CHARS + "\n---\n",  # HEAD_CHARS 에서 잘려 끝 줄이 없음
    "yaml": _head("security_level: [C"),
    "not_map": _head("- C"),
    "empty": _head(""),
}


@pytest.mark.parametrize(("doc", "head", "reason"), [
    (C_DOC, C_HEAD, None),                       # 둘 다 볼 수 있음
    (A_FIN_DOC, A_FIN_HEAD, None),               # 둘 다 A급이지만 자기 부서
    (C_DOC, A_HR_HEAD, "grade_a_denied"),        # 문서는 일반, 대기 판이 다른 부서 A급
    (A_FIN_DOC, A_HR_HEAD, "grade_a_denied"),    # 문서는 자기 부서 A급, 대기 판이 다른 부서 A급
    (A_HR_DOC, C_HEAD, "grade_a_denied"),        # 문서가 소속 밖 A급(지금 규칙)
    (B_DOC, _head("allowed_depts: [FIN]"), None),                         # 판 등급 없음 → 문서 등급(B)
    (B_DOC, _head("security_level: C", "allowed_depts: ALL_EMP"), "header_unreadable"),  # 등급과 상관없이 목록이 아님
    (A_FIN_DOC, _head("allowed_depts: [HR]"), "grade_a_denied"),          # 판 등급 없음 → 문서 등급(A), 판 열람 부서 밖
    (C_DOC, _head("security_level: A", "allowed_depts: FIN"), "header_unreadable"),  # A급 판의 열람 부서가 목록이 아님
    (C_DOC, _head("security_level: A"), "header_unreadable"),                       # A급 판에 열람 부서 없음
    *[(C_DOC, raw, "header_unreadable") for raw in UNREADABLE.values()],
])
@pytest.mark.parametrize("role", ["ADMIN", "DEPT_MANAGER"])
def test_review_access_table(doc, head, reason, role):
    access = _review_access(default_reader(_ctx(role, "FIN")), doc, {"head": head[:HEAD_CHARS]})
    # 기본값(12-31 사용자, #237 검토 4): ADMIN 도 A급 없음 · review_a 없음 → 못 보는 문서는 막힘
    expected_reason = "grade_a_denied" if role == "ADMIN" and doc is A_FIN_DOC and reason is None else reason
    assert access == (expected_reason is not None, expected_reason)
    assert _review_access(default_reader(_ctx("COMPANY_ADMIN", "FIN")), doc, {"head": head[:HEAD_CHARS]}) == (False, None)


@pytest.mark.parametrize(("doc", "head"), [
    (B_HR_DOC, C_HEAD),                                                   # 문서가 다른 부서 B급
    (C_DOC, _head("security_level: B", "allowed_depts: [HR]")),           # 대기 판이 다른 부서 B급
    (C_DOC, _head("allowed_depts: [HR]")),
])
def test_a_manager_reviews_only_what_the_own_department_may_read(doc, head):
    """19차 39줄 "본인이 `allowed_depts` 에 포함된 경우만". 시스템 관리자도 기본값에서는 못 보는 문서를 검수하지 못함(12-31 사용자)."""
    assert _review_access(default_reader(_ctx("DEPT_MANAGER", "FIN")), doc, {"head": head}) == (True, "dept_forbidden")
    assert _review_access(default_reader(_ctx("ADMIN", "FIN")), doc, {"head": head}) == (True, "dept_forbidden")


def test_review_access_counts_extra_depts():
    assert _review_access(default_reader(_ctx("DEPT_MANAGER", "HR", extra=("FIN",))), C_DOC, {"head": A_FIN_HEAD}) == (False, None)
