"""`system_setting('pack_gate')` — 업무 팩을 바꿀 때 평가 결과가 넘어야 하는 기준(26차 3-2 · 3-4). 다음 전환부터 반영됨.

못 넘으면 막을지 사유를 받을지는 `pack_gate_mode`(26차 3-5). 열람 누수와 법령 혼입 0건은 "절대 차단"이라 설정이 아니라 코드(`settings/packs.py`).
모든 칸이 필수(기본을 채우지 않음). DB CHECK(증분 20261227_10)와 판정이 같고 통합 시험이 견준다.
"""
from typing import Annotated

from pydantic import Field, StrictInt

from rag_shared.policy.who import PolicyModel

Ratio = Annotated[float, Field(strict=True, gt=0, le=1)]


class PackGate(PolicyModel):
    recall_at_5: Ratio
    citation_precision: Ratio
    evaluation_days: Annotated[StrictInt, Field(ge=1, le=90)]  # 평가한 지 이만큼까지만 봄(DB 시각)


DEFAULT_PACK_GATE = PackGate(recall_at_5=0.85, citation_precision=0.90, evaluation_days=14)
