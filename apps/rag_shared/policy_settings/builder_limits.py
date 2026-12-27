"""`system_setting('builder_limits')` — 사규 빌더가 받는 글의 길이와 개수(builder.md 5.3). 다음 요청부터 반영됨.

업로드 API 는 근거의 개수(`sources_max_items`)만 봄. 기본값은 builder.md 5.3, 범위는 원문 없음.
모든 칸이 필수(기본을 채우지 않음). DB CHECK(증분 20261231_06)와 판정이 같고 통합 시험이 견준다.
"""
from typing import Annotated

from pydantic import Field, StrictInt

from rag_shared.policy.who import PolicyModel

Chars = Annotated[StrictInt, Field(ge=100, le=200_000)]
Items = Annotated[StrictInt, Field(ge=1, le=200)]


class BuilderLimits(PolicyModel):
    instructions_max_chars: Chars
    sources_max_items: Items  # 양식 · 사규 · 법령의 합. 발행할 때는 그 가운데 문서
    sections_max_items: Items
    heading_max_chars: Chars  # 조항 제목 · 요약 각각
    section_text_max_chars: Chars
    evidence_max_chars: Chars  # 조항 하나를 만들 때 LLM 에 보낼 근거의 합
    markdown_max_chars: Chars  # 완성본. 글자 수 × 3 + 4,096 이 `request_limits.max_body_bytes` 보다 크면 그것도 함께 올림


DEFAULT_BUILDER_LIMITS = BuilderLimits(instructions_max_chars=1_000, sources_max_items=10, sections_max_items=50, heading_max_chars=200,
                                       section_text_max_chars=4_000, evidence_max_chars=12_000, markdown_max_chars=20_000)
