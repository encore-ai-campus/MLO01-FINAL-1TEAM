"""`system_setting('original_reconcile')` — 원본 저장소에서 밖에서 지워진 원본의 문서를 언제 내릴지(16차 172줄). 다음 주기(5분)부터 반영됨.

삭제 표시가 남는 저장소(S3)에서는 바로, 흔적이 없는 저장소(공유 폴더)에서는 `confirm_minutes` 동안 계속 없을 때 내림. 견준 문서의 절반 이상이
없으면 한 건도 내리지 않는 것은 끌 수 없는 규칙(`original_reconcile.judge`). 수는 원문 없음.
모든 칸이 필수(기본을 채우지 않음). DB CHECK(증분 20261231_06)와 판정이 같고 통합 시험이 견준다.
"""
from typing import Annotated

from pydantic import Field, StrictBool, StrictInt

from rag_shared.policy.who import PolicyModel


class OriginalReconcilePolicy(PolicyModel):
    close_removed: StrictBool  # 거짓이면 세고 알리기만
    confirm_minutes: Annotated[StrictInt, Field(ge=10, le=1440)]
    max_removed: Annotated[StrictInt, Field(ge=1, le=1000)]  # 24시간에 저절로 내리는 수. 넘으면 한 건도 내리지 않고 알림


DEFAULT_ORIGINAL_RECONCILE = OriginalReconcilePolicy(close_removed=True, confirm_minutes=30, max_removed=5)
