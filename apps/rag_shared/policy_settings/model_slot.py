"""`system_setting('model_<자리>')` — 그 자리에서 쓰는 모델(`champion`)과 점수만 내는 모델(`shadow`). 다음 요청부터 반영됨.

둘 다 비면 모델 없이 지금 규칙만. 판은 `model_artifact` 의 것이고 있는 판인지 · 관문을 지났는지는 저장하는 API 가 봄(DB CHECK 는 다른 표를 못 읽음).
틀렸을 때 할 일은 자리 표(`rag_shared.models.slots`)에 있어 여기서 바꾸지 못함. DB CHECK(증분 20261228_03)와 판정이 같고 통합 시험이 견준다.
"""
from typing import Annotated

from pydantic import Field, StrictInt, StringConstraints

from rag_shared.policy.who import PolicyModel


class ModelRef(PolicyModel):
    version: Annotated[StrictInt, Field(ge=1, le=999_999_999)]  # MLflow 에 등록된 판의 번호
    sha256: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]  # 모델 파일의 해시


class ModelChoice(PolicyModel):
    champion: ModelRef | None
    shadow: ModelRef | None


NO_MODEL = ModelChoice(champion=None, shadow=None)
