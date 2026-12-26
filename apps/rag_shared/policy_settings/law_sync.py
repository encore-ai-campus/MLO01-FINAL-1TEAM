"""`system_setting('law_sync')` — 법령을 법제처와 맞출지, 어느 법을 더하고 뺄지. 다음 실행부터 반영됨.

모든 칸이 필수(기본을 채우지 않음). DB CHECK(증분 20261225_03)와 판정이 같고 통합 시험이 견준다. 없는 번호는 모양이 맞아 막지 못하고,
그 법만 작업에서 실패로 남는다.
"""
from typing import Annotated

from pydantic import StrictBool, StringConstraints, model_validator

from rag_shared.laws import LAW_ID
from rag_shared.policy.permission import PolicyModel, _check_unique

LawId = Annotated[str, StringConstraints(strict=True, pattern=rf"^{LAW_ID}$")]  # 법령 `001872`, 행정규칙 `ADM-21828`


class LawSyncPolicy(PolicyModel):
    enabled: StrictBool  # 끄면 더 받지 않고 `extra_law_ids` 를 보지 않음. `excluded_law_ids` 는 그대로 들음. 바깥으로 나갈 수 없는 회사
    extra_law_ids: tuple[LawId, ...]  # 지금 들어 있는 법 말고 더 받을 법
    excluded_law_ids: tuple[LawId, ...]  # 쓰지 않을 법: 검색에서 빠지고 받지도 않음

    @model_validator(mode="after")
    def check_lists(self):
        _check_unique(self.extra_law_ids, "extra_law_ids")
        _check_unique(self.excluded_law_ids, "excluded_law_ids")
        if set(self.extra_law_ids) & set(self.excluded_law_ids):
            raise ValueError("a law must not be in both extra_law_ids and excluded_law_ids")
        return self


DEFAULT_LAW_SYNC = LawSyncPolicy(enabled=True, extra_law_ids=(), excluded_law_ids=())
