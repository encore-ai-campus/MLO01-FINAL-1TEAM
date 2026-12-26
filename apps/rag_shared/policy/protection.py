"""핵심 보호: A급 문서를 누구에게 어디까지 막는지(회사별 규칙 조립 계획 3.4, APP · PIPE 공용).

- 회사 설정으로 바꾸지 못한다. 기준이 다른 회사에는 묶음(`Protection`)을 바꿔 배포한다. 묶음을 고르는 설정 · 환경 변수는 없다.
- 흐름 코드는 갈래(`Gate`)와 여기의 함수 이름만 말하고 등급을 견주지 않는다(`tests/security/test_grade_checks.py`). SQL 은 `protection_sql`.
- 여기 없는 갈래: 열람 값 · 소관 부서 바꾸기(ⓓ), 반려 이력, 남의 업로드 작업. 지금은 `ADMIN` 전용 입구나 열람 집합이 막아 등급을 보지 않는다.
"""
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from enum import Enum
from typing import Any, Literal

from rag_shared.auth_context import AuthContext
from rag_shared.source_check import SECURITY_LEVELS

GRADE_A = "A"
# 정책 편집 · 감사 조회 · 사전 편집 역할의 상한, 신고 검수 `scope: all` 을 받는 역할(행 거르기 전, 계획 1.2)
ADMIN = "ADMIN"


class Gate(Enum):
    READ = "read"  # ⓐ1 검색 · 답변 · 원문 · 지난 판 한 건, 같은 조건을 쓰는 신고 인용 · 그래프가 가리키는 문서
    DERIVE = "derive"  # ⓐ2 소속과 상관없이 쓰지 않음: 그래프의 출처 · 개념 태그 · 질의 확장 · 사전 · 팩 · 내보내기 · 지난 판 검색 · OJT 에서 온 질문


@dataclass(frozen=True)
class Protection:
    """보호 묶음."""
    grade: str = GRADE_A
    reader_depts: frozenset[str] = frozenset()  # 전사 열람 대상: 주 부서가 여기 들면 소속 밖 A급도 읽음(ⓐ1 만). 기본은 없음


PROTECTION = Protection()


@dataclass(frozen=True)
class Shield:
    """한 사람에게 걸 조건: 보호 등급 문서는 허용 부서가 `depts` 와 겹칠 때만. `depts` 가 None 이면 누구도."""
    grade: str
    depts: tuple[str, ...] | None

    def lets(self, level: Any, allowed_depts: Collection[str]) -> bool:
        return level != self.grade or (self.depts is not None and not set(self.depts).isdisjoint(allowed_depts))


def own_depts(ctx: AuthContext) -> tuple[str, ...]:
    """주 부서와 겸직 부서."""
    return tuple(d for d in (ctx.dept_code, *ctx.extra_depts) if d)


def read_shield(ctx: AuthContext) -> Shield | None:
    """읽기(ⓐ1)에서 이 사람에게 걸 조건. 전사 열람 대상이면 없음(None). 문서 보기 규칙을 넓히지는 않음: 직원은 열람 집합이 그대로 막음."""
    if ctx.status == "ACTIVE" and ctx.dept_code in PROTECTION.reader_depts:
        return None
    return Shield(PROTECTION.grade, own_depts(ctx))


def derive_shield() -> Shield:
    """ⓐ2 의 조건: 누구에게도."""
    return Shield(PROTECTION.grade, None)


def withheld(level: Any) -> bool:
    """ⓐ2 에서 쓰지 않는 등급인지. 등급을 모르는 값은 False 라, 읽을 수 없는 값을 닫아야 하는 자리는 `derivable`."""
    return level == PROTECTION.grade


def derivable(level: Any) -> bool:
    """ⓐ2 에 쓸 수 있다고 아는 등급인지. 모르는 값은 False."""
    return level in SECURITY_LEVELS and not withheld(level)


def denial_reason(*levels: Any) -> Literal["grade_a_denied", "dept_forbidden"]:
    """`acl_denied` 감사의 거부 사유: 막은 쪽 등급(문서 · 판) 가운데 보호 등급이 있으면 `grade_a_denied`, 아니면 `dept_forbidden`(열람 범위 밖)."""
    return "grade_a_denied" if PROTECTION.grade in levels else "dept_forbidden"
