"""`system_setting('offboarding_purge')` — 퇴사자의 이메일 · 사번을 문서에서 지우는 밤 작업(`purge_offboarded`)이 누구를 언제 지울지.

원문: 가리기는 17차 58 ~ 60줄, 퇴사 처리의 값 `access_end_date_expired` 는 23차 74줄과 25차 39줄. `wait_days` · `min_digits` · `max_documents` 의 기본값은 원문이 없다.
모든 칸이 필수(기본을 채우지 않음). DB CHECK(증분 20261229_01)와 판정이 같고 통합 시험이 견준다.
"""
from typing import Annotated

from pydantic import AfterValidator, Field, StrictBool, StrictInt, StringConstraints, field_validator

from rag_shared.policy.who import PolicyModel, check_unique


def _trimmed(reason: str) -> str:
    if reason != reason.strip() or "\x00" in reason:
        raise ValueError("reasons must be trimmed and without NUL")
    return reason


Reason = Annotated[str, StringConstraints(strict=True, min_length=1, max_length=100), AfterValidator(_trimmed)]


class OffboardingPurge(PolicyModel):
    enabled: StrictBool
    # 계정을 막은 감사(`deactivate`)의 `reason` 가운데 퇴사로 볼 것. 여기 없는 것(휴직일 수 있음)은 지우지 않고 건수로 알림
    reasons: Annotated[tuple[Reason, ...], Field(min_length=1)]
    wait_days: Annotated[StrictInt, Field(ge=0, le=365)]  # 막은 뒤 기다리는 날: 계약 연장이나 잘못된 처리를 되돌릴 시간
    min_digits: Annotated[StrictInt, Field(ge=7, le=20)]  # 숫자뿐인 사번은 이 자릿수부터 찾음: 짧으면 금액 · 전화 · 연월과 겹침
    max_documents: Annotated[StrictInt, Field(ge=1, le=100000)]  # 한 사람의 값이 든 문서가 이보다 많으면 지우지 않고 알림: 공용 메일함일 수 있음

    @field_validator("reasons")
    @classmethod
    def check_reasons(cls, reasons: tuple[str, ...]) -> tuple[str, ...]:
        check_unique(reasons, "reasons")
        return reasons


DEFAULT_OFFBOARDING_PURGE = OffboardingPurge(enabled=True, reasons=("access_end_date_expired",), wait_days=30, min_digits=8, max_documents=20)
