"""`system_setting('training_data')` — 검수자가 표시한 답변으로 학습 자료를 만들지. 기본은 꺼짐(리니지 · MLflow 계획 6절).

켜면 표시된 답변의 기록은 `answer_record.keep_days` 가 지나도 남고(질문 · 답변 · 사용자는 없음), 끄면 다음 밤에 함께 지워진다.
DB CHECK(증분 20261228_06)와 판정이 같고 통합 시험이 견준다. 읽는 곳은 DB 함수 둘과 작업 `build_training_data`.
"""
from pydantic import StrictBool

from rag_shared.policy.who import PolicyModel


class TrainingData(PolicyModel):
    enabled: StrictBool


DEFAULT_TRAINING_DATA = TrainingData(enabled=False)
