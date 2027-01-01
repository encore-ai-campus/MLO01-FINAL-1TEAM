"""권한의 기본값 표. 기획 원문(서비스 기획서 v2.0 42 ~ 49줄, 14차 37줄, 19차 36 · 39줄, 22차 77줄)과 12-31 사용자 결정(#237 검토 4: 시스템 관리자는 처리 확인만, 문서 내용은 소속 부서 직원 수준).
전사 관리자의 줄은 모두 `O`: "모든 문서와 모든 일"(12-26 · 12-27 사용자, 설계서 7장).

요청자는 인사팀(HR). 줄마다 (문서의 자리, 등급) 칸의 답이고 `O` 는 됨, `.` 은 안 됨.
"""
from uuid import UUID

from rag_shared.auth_context import AuthContext

# 칸 → (소관 부서, 열람 부서, 등급). "열어 준"은 다른 부서 소관인데 인사팀에도 연 문서
DOCUMENTS = {
    ("자기 부서", "A"): ("HR", ["HR"], "A"), ("소관이지만 안 열림", "A"): ("HR", ["LGL"], "A"),
    ("열어 준 다른 부서", "A"): ("FIN", ["FIN", "HR"], "A"), ("다른 부서", "A"): ("FIN", ["FIN"], "A"),
    ("자기 부서", "B"): ("HR", ["HR"], "B"), ("소관이지만 안 열림", "B"): ("HR", ["LGL"], "B"),
    ("열어 준 다른 부서", "B"): ("FIN", ["FIN", "HR"], "B"), ("다른 부서", "B"): ("FIN", ["FIN"], "B"),
    ("자기 부서", "C"): ("HR", ["ALL_EMP"], "C"), ("다른 부서", "C"): ("FIN", ["ALL_EMP"], "C"),
    ("자기 부서", "D"): ("HR", ["PUBLIC"], "D"), ("다른 부서", "D"): ("FIN", ["PUBLIC"], "D"),
}
#                      A: 자기 소관 연 다른  B: 자기 소관 연 다른  C: 자기 다른  D: 자기 다른
VIEW = {
    "전사 관리자":       "OOOO OOOO OO OO",
    "시스템 관리자":      ".... O.O. OO OO",
    "부서 관리자":        "O.O. O.O. OO OO",
    "겸직 부서 관리자":    "O.OO O.OO OO OO",
    "사원":             ".... O.O. OO OO",
    "신입":             ".... O.O. OO OO",
    "겸직 사원":         ".... O.OO OO OO",
    "한시 사원":         ".... O.OO OO OO",  # 재무팀을 한시로 받음: B급까지만(23차 121줄)
    "한시 부서 관리자":    "O.O. O.OO OO OO",
    "한시 부서 관리자(법무)": "O.O. OOO. OO OO",  # 소관이지만 안 열린 문서가 읽기로만 열림(19차 39줄: 관리는 열린 것만)
    "승인 전":          ".... .... .. OO",
    "비로그인":          ".... .... .. OO",
}
# 하는 일의 기본값: 행위들 → 역할마다의 줄. 근거는 서비스 기획서 64줄, 14차 37줄, 16차 229줄, 19차 36 · 39 · 40줄, 22차 77 · 78줄. 여기 없는 역할은 안 됨.
# 겸직 부서의 소관 문서를 관리하거나 올리는지는 원문에 없어 겸직한 사람은 견주지 않음
EVERYTHING, OWN_AND_OPEN, NOTHING = "OOOO OOOO OO OO", "O... O... O. O.", ".... .... .. .."
WHAT = {
    ("browse", "extend", "expire", "verify", "abandon", "unpublish"): {"시스템 관리자": EVERYTHING, "부서 관리자": OWN_AND_OPEN},
    ("view_rejections",): {"시스템 관리자": VIEW["시스템 관리자"], "부서 관리자": OWN_AND_OPEN},
    ("update_acl", "change_owner", "set_discoverable"): {"시스템 관리자": EVERYTHING},
    ("rollback", "reactivate"): {"시스템 관리자": VIEW["시스템 관리자"]},
    ("approve", "reject"): {"시스템 관리자": VIEW["시스템 관리자"], "부서 관리자": OWN_AND_OPEN},
    ("upload_version",): {"시스템 관리자": VIEW["시스템 관리자"], "부서 관리자": OWN_AND_OPEN, "사원": ".... O... O. ..", "신입": ".... O... O. .."},
}
for _rows in WHAT.values():
    _rows["전사 관리자"] = EVERYTHING
_ROLE = {"전사 관리자": "COMPANY_ADMIN", "시스템 관리자": "ADMIN", "부서 관리자": "DEPT_MANAGER", "겸직 부서 관리자": "DEPT_MANAGER", "사원": "EMPLOYEE", "신입": "NEW_HIRE", "겸직 사원": "EMPLOYEE", "한시 사원": "EMPLOYEE", "한시 부서 관리자": "DEPT_MANAGER", "한시 부서 관리자(법무)": "DEPT_MANAGER", "승인 전": "EMPLOYEE"}


def requester(who: str) -> AuthContext:
    if who == "비로그인":
        return AuthContext(principal_type="anonymous", active_pack="it_service", snapshot_at="2026-12-27T00:00:00+09:00")
    return AuthContext(principal_type="user", user_id=UUID(int=1), status="PENDING" if who == "승인 전" else "ACTIVE", role=_ROLE[who], dept_code="HR",
                       extra_depts=["FIN"] if who.startswith("겸직") else [], granted_depts=["LGL" if who.endswith("(법무)") else "FIN"] if who.startswith("한시") else [], active_pack="it_service", snapshot_at="2026-12-27T00:00:00+09:00")


def does(rows: dict[str, str], who: str) -> str:
    """하는 일의 줄. 한시로 받은 부서는 읽기에만 들어 하는 일은 받기 전과 같음."""
    return rows.get(who.removeprefix("한시 ").removesuffix("(법무)"), NOTHING)


def opened(row: str) -> set[tuple[str, str]]:
    """표의 한 줄에서 `O` 인 칸들."""
    marks = row.replace(" ", "")
    return {cell for cell, mark in zip(DOCUMENTS, marks, strict=True) if mark == "O"}
