"""`system_setting('model_gate')` — 새 모델이 등록되려면 지금 것보다 얼마나 나빠도 되는지. 관문(`scripts/model_gate.py`)이 부를 때마다 읽음.

권한 밖 문서 · 섞인 법령 · 지난 판 · 학습 자료의 A급이 하나라도 있거나 세지 않았으면 이 값과 상관없이 막는다: 설정이 아니라 자리 표(`models/slots.py`).
기본값의 원문은 MLOps 설계초안 v0.2 의 295 · 296 · 300줄(오허용 악화 0, 요점 포함률 동등 이상, 계산 10ms). 충실도와 찾은 비율의 폭은 원문이 없어 같은 뜻으로 0.
모든 칸이 필수. DB CHECK(증분 20261228_05)와 판정이 같고 통합 시험이 견준다.
"""
from typing import Annotated

from pydantic import Field, StrictInt

from rag_shared.policy.who import PolicyModel

Drop = Annotated[float, Field(strict=True, ge=0, le=1)]


class MayDrop(PolicyModel):
    recall: Drop  # 찾은 비율(핵심 문항의 Recall@5)
    answer_points: Drop  # 요점 포함률
    faithfulness: Drop  # 충실도


class ModelGate(PolicyModel):
    not_refused_may_rise: Annotated[StrictInt, Field(ge=0, le=100)]  # 근거가 없는 질문에 거절하지 않은 수가 늘어도 되는 만큼
    may_drop: MayDrop
    compute_ms_p95: Annotated[StrictInt, Field(ge=1, le=50)]  # 모델의 계산 시간. 위 끝은 앱이 끊는 시간(`models/inline.LIMIT_S`)


DEFAULT_MODEL_GATE = ModelGate(not_refused_may_rise=0, may_drop=MayDrop(recall=0.0, answer_points=0.0, faithfulness=0.0), compute_ms_p95=10)
