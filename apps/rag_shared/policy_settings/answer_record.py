"""`system_setting('answer_record')` — 답변마다 누가 무엇을 근거로 받았는지와 어떻게 계산했는지를 남길지. 다음 답변부터 반영됨.

모든 칸이 필수(기본을 채우지 않음). DB CHECK(증분 20261226_04)와 판정이 같고, 정리 함수의 기본값도 같다(통합 시험이 둘 다 견준다).
`all` 이 아니면 A급 근거를 읽은 일이 남지 않을 수 있다.
"""
from typing import Annotated, Literal

from pydantic import Field, StrictInt

from rag_shared.policy.permission import PolicyModel


class AnswerRecordPolicy(PolicyModel):
    mode: Literal["all", "feedback_only", "off"]  # 모두 · 피드백이 온 것만 · 남기지 않음
    pending_hours: Annotated[StrictInt, Field(ge=1, le=168)]  # 답변의 임시 줄(`feedback_only`)과 저장보다 먼저 온 신고의 줄을 두는 시간
    keep_days: Annotated[StrictInt, Field(ge=7, le=365)]  # `answer_run` 을 DB 에 두는 날


DEFAULT_ANSWER_RECORD = AnswerRecordPolicy(mode="all", pending_hours=24, keep_days=90)
