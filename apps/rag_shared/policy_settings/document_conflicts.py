"""`system_setting('document_conflicts')` — 규정끼리 부딪칠 때의 회사 기본 우선순위와, 올린 문서에서 부딪치는 조항을 찾을지. 다음 요청과 다음 작업부터 반영됨.

기본 `department`(부서 최신 세칙 우선)의 원문은 서비스 기획서 v2.0 65줄 · 시나리오 v2.5 104줄 · QA 기준서 65줄. 쌍마다 정한 값이 이 값을 이긴다.
`on_upload` 와 두 하한의 기획 원문은 없음: 사용자(12-28)가 올릴 때 걸러 담당자에게 보내자고 했고, 하한은 사규 46건에서 재서 골랐다.
`chunk_similarity_min` 은 임베딩 모델과 문서 쪼개기에 묶인 값이라, 둘 가운데 하나를 바꾸면 다시 잰다.
모든 칸이 필수(기본을 채우지 않음). DB CHECK(증분 20261231_05)와 판정이 같고 통합 시험이 견준다.
"""
from typing import Annotated, Literal

from pydantic import Field

from rag_shared.policy.who import PolicyModel

Ratio = Annotated[float, Field(strict=True, gt=0, le=1)]
Priority = Literal["department", "company_wide", "ask_owner"]


class DocumentConflicts(PolicyModel):
    priority: Priority
    on_upload: Literal["off", "notify", "hold"]  # 찾지 않음 · 게시하고 담당자에게 알림 · 게시하지 않고 검수로
    chunk_similarity_min: Ratio  # 견줄 조각을 고르는 하한(임베딩의 닮음)
    line_similarity_min: Ratio  # 두 줄이 같은 일을 말한다고 볼 하한(숫자를 뺀 글자의 겹침)


DEFAULT_DOCUMENT_CONFLICTS = DocumentConflicts(priority="department", on_upload="notify", chunk_similarity_min=0.35, line_similarity_min=0.30)
