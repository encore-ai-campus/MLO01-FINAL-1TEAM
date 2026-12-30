"""핵심 보호: A급 문서를 누구에게 어디까지 막는지(회사별 규칙 조립 계획 3.4, APP · PIPE 공용).

- 회사 설정으로 바꾸지 못한다. 기준이 다른 회사에는 묶음(`Protection`)을 바꿔 배포한다. 묶음을 고르는 설정 · 환경 변수는 없다.
- 흐름 코드는 갈래(`Gate`)와 여기의 함수 이름만 말하고 등급을 견주지 않는다(`tests/security/test_grade_checks.py`). SQL 은 `protection_sql`.
- 행위마다 어느 갈래인지와 회사 규칙은 `permission`. 여기 없는 갈래: 남의 업로드 작업(`ADMIN` 과 올린 사람만이라 등급을 보지 않는다).
"""
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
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
    HANDLE = "handle"  # ⓐ3 새 판 올리기 · 되돌리기 · 되살리기 · 바뀐 글 받기 · 사전 편집 화면의 관련 문서 · 사전 후보
    CREATE = "create"  # 새 문서 올리기: 숨길 지금 문서가 없음
    REVIEW = "review"  # ⓑ 변경점 · 승인 · 반려 · 반려 이력. 머리말을 못 읽는 판도 같게
    RECORD = "record"  # ⓒ 문서 목록 · 상세 · 복원 작업(본문 없이 제목 · 상태)


Passer = Callable[[AuthContext, str | None], bool]  # (요청자, 문서의 소관 부서)


def _admin(ctx: AuthContext, dept_owner: str | None) -> bool:
    return ctx.role == ADMIN


def _own_dept_manager(ctx: AuthContext, dept_owner: str | None) -> bool:
    if not ctx.dept_code:
        return False
    return ctx.role == "DEPT_MANAGER" and dept_owner == ctx.dept_code


def _anyone(ctx: AuthContext, dept_owner: str | None) -> bool:
    return True


def _outside_passers() -> dict[Gate, tuple[Passer, ...]]:
    return {Gate.CREATE: (_anyone,), Gate.HANDLE: (), Gate.REVIEW: (_admin,), Gate.RECORD: (_admin, _own_dept_manager)}


@dataclass(frozen=True)
class Protection:
    """보호 묶음."""
    grade: str = GRADE_A
    discoverable: str = "B"  # 못 보는 사람에게 제목 · 소관 부서를 알려 줄 수 있는 등급. A급은 DB CHECK 도 막음
    outside: Mapping[Gate, tuple[Passer, ...]] = field(default_factory=_outside_passers)  # 소속 밖 A급이어도 그 갈래를 지나가는 사람
    reader_depts: frozenset[str] = frozenset()  # 전사 열람 대상: 주 부서가 여기 들면 소속 밖 A급도 읽음(ⓐ1 만). 기본은 없음


PROTECTION = Protection()


@dataclass(frozen=True)
class Shield:
    """한 사람에게 걸 조건: 보호 등급 문서는 허용 부서가 `depts` 와 겹칠 때만. `depts` 가 None 이면 누구도."""
    grade: str
    depts: tuple[str, ...] | None

    def lets(self, level: Any, allowed_depts: Collection[str]) -> bool:
        if level != self.grade:
            return True
        return self.depts is not None and not set(self.depts).isdisjoint(allowed_depts)


def own_depts(ctx: AuthContext) -> tuple[str, ...]:
    """주 부서와 겸직 부서."""
    return tuple(d for d in (ctx.dept_code, *ctx.extra_depts) if d)


def own_shield(ctx: AuthContext) -> Shield:
    """보호 등급 문서는 자기 부서(주 · 겸직)가 허용 부서에 있을 때만."""
    return Shield(PROTECTION.grade, own_depts(ctx))


def read_shield(ctx: AuthContext) -> Shield | None:
    """읽기(ⓐ1)에서 이 사람에게 걸 조건. 전사 열람 대상이면 없음(None). 문서 보기 규칙을 넓히지는 않음: 직원은 열람 집합이 그대로 막음."""
    if ctx.status == "ACTIVE" and ctx.dept_code in PROTECTION.reader_depts:
        return None
    return own_shield(ctx)


def derive_shield() -> Shield:
    """ⓐ2 의 조건: 누구에게도."""
    return Shield(PROTECTION.grade, None)


def withheld(level: Any) -> bool:
    """ⓐ2 에서 쓰지 않는 등급인지. 등급을 모르는 값은 False 라, 읽을 수 없는 값을 닫아야 하는 자리는 `derivable`."""
    return level == PROTECTION.grade


def derivable(level: Any) -> bool:
    """ⓐ2 에 쓸 수 있다고 아는 등급인지. 모르는 값은 False."""
    return level in SECURITY_LEVELS and not withheld(level)


def needs_admin(ctx: AuthContext, level: Any) -> bool:
    """ⓓ 보호 값 바꾸기: 보호 등급이 걸리면 소속과 상관없이 ADMIN 만."""
    return withheld(level) and not _admin(ctx, None)


def can_be_discoverable(level: Any) -> bool:
    """존재 공개를 켤 수 있는 등급인지."""
    return level == PROTECTION.discoverable


def is_outside(ctx: AuthContext, level: Any, allowed_depts: Collection[str]) -> bool:
    """소속 밖 A급인지: 보호 등급이고 허용 부서에 요청자의 주 부서 · 겸직이 없음. 역할은 보지 않음."""
    return not own_shield(ctx).lets(level, allowed_depts)


def passes_outside(gate: Gate, ctx: AuthContext, dept_owner: str | None = None) -> bool:
    """소속 밖 A급이어도 이 갈래를 지나가는 사람인지. READ 는 `read_shield`, DERIVE 는 지나갈 사람이 없음(표에 없어 KeyError)."""
    return any(passer(ctx, dept_owner) for passer in PROTECTION.outside[gate])


def blocks(gate: Gate, ctx: AuthContext, doc: Mapping[str, Any]) -> bool:
    """이 갈래에서 문서(지금 등급 · 허용 부서 · 소관 부서)가 이 사람에게 막히는지. 표에 없는 갈래(READ · DERIVE)는 문서와 상관없이 KeyError."""
    passes = passes_outside(gate, ctx, doc["dept_owner"])
    return is_outside(ctx, doc["security_level"], doc["allowed_depts"]) and not passes


def denial_reason(*levels: Any) -> Literal["grade_a_denied", "dept_forbidden"]:
    """`acl_denied` 감사의 거부 사유: 막은 쪽 등급(문서 · 판) 가운데 보호 등급이 있으면 `grade_a_denied`, 아니면 `dept_forbidden`(열람 범위 밖)."""
    return "grade_a_denied" if PROTECTION.grade in levels else "dept_forbidden"
