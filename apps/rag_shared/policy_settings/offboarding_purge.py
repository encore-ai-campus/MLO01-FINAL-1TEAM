"""`system_setting('offboarding_purge')` — 퇴사자의 이메일 · 사번을 문서에서 지우는 밤 작업(`purge_offboarded`)이 누구를 언제 지울지.

원문: 가리기는 17차 58 ~ 60줄, 퇴사 처리의 값 `access_end_date_expired` 는 23차 74줄과 25차 39줄, `resigned` 는 사람이 퇴사로 끈 것(17차 58줄, 16차 248줄 "사유: 퇴사"). `wait_days` · `min_digits` · `max_documents` 의 기본값은 원문이 없다.
모든 칸이 필수(기본을 채우지 않음). DB CHECK(증분 20261229_01)와 판정이 같고 통합 시험이 견준다.
"""
from datetime import date, datetime, time, timedelta
from typing import Annotated, Literal, get_args

from pydantic import AfterValidator, Field, StrictBool, StrictInt, StringConstraints, field_validator

from rag_shared.current_version import KST
from rag_shared.policy.who import PolicyModel, check_unique

END_DATE_PASSED = "access_end_date_expired"  # 이용 종료일이 지나 꺼진 까닭(23차 74줄, DB 함수 fn_deactivate_expired_accounts)
# 사람이 바로 끌 때 고르는 까닭: 계정이 샜거나 의심됨 · 휴직 · 퇴사. 글로 받지 않음: 되돌릴 수 없는 폐기가 이 값을 봄. 어느 것을 퇴사로 볼지는 `reasons`
Cause = Literal["security", "on_leave", "resigned"]
CAUSES = _, _, RESIGNED = get_args(Cause)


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

    def removal_on(self, closed_at: datetime, reason: str | None) -> date | None:
        """그때 그 까닭으로 꺼진 사람의 값을 지우는 날(한국 날짜). 꺼진 날과 지우는 날 사이에 `wait_days` 일이 온전히 있음: 회사가 폐기의 시각을 옮겨도 날은 같음.
        퇴사로 볼 까닭이 아니면 None. 폐기가 고를 때와 계정 화면이 알릴 때 같이 씀."""
        if reason not in self.reasons:
            return None
        return closed_at.astimezone(KST).date() + timedelta(days=self.wait_days + 1)

    def planned_removal(self, last_day: date, today: date) -> date | None:
        """아직 켜져 있는 사람의 값을 지울 수 있는 가장 빠른 날: 종료일 다음 날(이미 지났으면 오늘) 꺼진다고 봄.
        끄는 작업의 시각은 회사가 옮기고 낮에 손으로도 부르므로 시각은 셈에 넣지 않음. 실제로 더 늦게 꺼지면 그만큼 늦어질 뿐 일러지지 않음."""
        try:
            return self.removal_on(datetime.combine(max(last_day + timedelta(days=1), today), time(), KST), END_DATE_PASSED)
        except OverflowError:  # 9999년
            return None


DEFAULT_OFFBOARDING_PURGE = OffboardingPurge(enabled=True, reasons=(END_DATE_PASSED, RESIGNED), wait_days=30, min_digits=8, max_documents=20)
