"""`system_setting('index_profile')` — 문서를 쪼개는 숫자. 기본값은 메인기획 조각 규격(경계 계약 5.3)이고, 기본값이면 결과가 규격과 같다.

사내 문서 조각(`chunk` · `chunk_history`)이 생기기 전까지만 바꿀 수 있다. 그 뒤로 쪼개는 쪽은 첫 조각 때 적은 값(`pipeline_checkpoint` 의
`index-profile`)을 쓴다. 임베딩 입력 상한은 모델마다 달라 여기가 아니라 `EMBED_MAX_TOKENS` 와 모델 교체가 정한다.
모든 칸이 필수(기본을 채우지 않음). DB CHECK(증분 20261231_11)와 판정이 같고 통합 시험이 견준다. 값의 위 끝(10,000)은 원문 없음.
"""
from typing import Annotated, Self

from pydantic import Field, StrictInt, model_validator

from rag_shared.policy.who import PolicyModel

Size = Annotated[StrictInt, Field(ge=1, le=10_000)]


class Chunking(PolicyModel):
    # 합치기: 앞 조각이 target_min 미만이거나 지금 단위가 short_unit 미만이면 합침(합쳐서 target_max 이하)
    target_min_chars: Size
    target_max_chars: Size
    short_unit_chars: Size
    orphan_tail_chars: Size  # 이보다 짧은 단위는 합침 상한이 tail_merge_max 로 늘고, 나눈 조각이면 이웃에 붙음
    tail_merge_max_chars: Size
    table_max_chars: Size  # 표 문단은 여기까지 한 조각에 담고, 넘으면 행 단위로 나눔
    heading_extra_chars: Size  # 제목 줄이나 tiny 미만인 조각을 이웃에 붙일 때 table_max 에 더하는 여유
    tiny_chars: Size
    body_min_tokens: Size  # 머리가 아무리 길어도 본문 예산은 이만큼
    # 법령: 나뉜 조문의 둘째 조각부터 붙이는 `[상위 조문] {첫 줄}`
    law_lead_max_chars: Size
    law_lead_min_chars: Size  # 첫 줄이 이보다 짧으면 붙이지 않음
    lead_repeat_max_chars: Size  # 첫 조각이 이보다 짧고 앞 글자들이 첫 줄과 같으면 되풀이라 뺌
    lead_repeat_prefix_chars: Size

    @model_validator(mode="after")
    def _in_order(self) -> Self:
        if not self.target_min_chars < self.target_max_chars <= self.tail_merge_max_chars <= self.table_max_chars:
            raise ValueError("target_min_chars < target_max_chars <= tail_merge_max_chars <= table_max_chars")
        return self


class IndexProfile(PolicyModel):
    chunking: Chunking


DEFAULT_INDEX_PROFILE = IndexProfile(chunking=Chunking(
    target_min_chars=280, target_max_chars=880, short_unit_chars=220, orphan_tail_chars=150, tail_merge_max_chars=1050, table_max_chars=1100,
    heading_extra_chars=250, tiny_chars=40, body_min_tokens=250, law_lead_max_chars=120, law_lead_min_chars=12, lead_repeat_max_chars=40,
    lead_repeat_prefix_chars=15))
