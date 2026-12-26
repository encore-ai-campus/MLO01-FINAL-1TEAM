"""핵심 보호: A급 문서를 누구에게 어디까지 막는지(회사별 규칙 조립 계획 3.4, APP · PIPE 공용).

- 회사 설정으로 바꾸지 못한다. 고르는 설정 · 환경 변수는 없다. 누가 볼 수 있는지는 `document_view`.
- 흐름 코드는 갈래(`Gate`)와 여기의 함수 이름만 말하고 등급을 견주지 않는다(`tests/security/test_grade_checks.py`). SQL 은 `protection_sql`.
- 행위마다 어느 갈래인지와 회사 규칙은 `permission`. 여기 없는 갈래: 남의 업로드 작업(`ADMIN` 과 올린 사람만이라 등급을 보지 않는다).
"""
from enum import Enum
from typing import Any, Literal

from rag_shared.auth_context import AuthContext
from rag_shared.policy.who import has_role
from rag_shared.source_check import SECURITY_LEVELS, WHOLE

GRADE_A = "A"
DISCOVERABLE = "B"  # 못 보는 사람에게 제목 · 소관 부서를 알려 줄 수 있는 등급. A급은 DB CHECK 도 막음
# 정책 편집 · 감사 조회 · 사전 편집 역할의 상한, 신고 검수 `scope: all` 을 받는 역할(행 거르기 전, 계획 1.2)
ADMIN = "ADMIN"


class Gate(Enum):
    READ = "read"  # ⓐ1 검색 · 답변 · 원문 · 지난 판 한 건, 같은 조건을 쓰는 신고 인용 · 그래프가 가리키는 문서
    DERIVE = "derive"  # ⓐ2 소속과 상관없이 쓰지 않음: 그래프의 출처 · 개념 태그 · 질의 확장 · 사전 · 팩 · 내보내기 · 지난 판 검색 · OJT 에서 온 질문
    HANDLE = "handle"  # ⓐ3 새 판 올리기 · 되돌리기 · 되살리기 · 바뀐 글 받기 · 사전 편집 화면의 관련 문서 · 사전 후보
    CREATE = "create"  # 새 문서 올리기: 숨길 지금 문서가 없음
    REVIEW = "review"  # ⓑ 변경점 · 승인 · 반려 · 반려 이력. 머리말을 못 읽는 판도 같게
    RECORD = "record"  # ⓒ 문서 목록 · 상세 · 복원 작업(본문 없이 제목 · 상태)


def withheld(level: Any) -> bool:
    """ⓐ2 에서 쓰지 않는 등급인지. 등급을 모르는 값은 False 라, 읽을 수 없는 값을 닫아야 하는 자리는 `derivable`."""
    return level == GRADE_A


def derivable(level: Any) -> bool:
    """ⓐ2 에 쓸 수 있다고 아는 등급인지. 모르는 값은 False."""
    return level in SECURITY_LEVELS and not withheld(level)


def needs_admin(ctx: AuthContext, level: Any) -> bool:
    """ⓓ 보호 값 바꾸기: 보호 등급이 걸리면 소속과 상관없이 시스템 관리자와 전사 관리자만."""
    return withheld(level) and not has_role(ctx, (ADMIN,))


def can_be_discoverable(level: Any) -> bool:
    """존재 공개를 켤 수 있는 등급인지."""
    return level == DISCOVERABLE


def department_only(level: Any) -> bool:
    """전 직원에게 열리지 않는 등급인지(A · B). 모르는 값도 그렇다고 봄."""
    return level not in WHOLE.values()


def denial_reason(*levels: Any) -> Literal["grade_a_denied", "dept_forbidden"]:
    """`acl_denied` 감사의 거부 사유: 막은 쪽 등급(문서 · 판) 가운데 보호 등급이 있으면 `grade_a_denied`, 아니면 `dept_forbidden`(열람 범위 밖)."""
    return "grade_a_denied" if GRADE_A in levels else "dept_forbidden"
