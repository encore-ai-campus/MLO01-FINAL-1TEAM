"""`system_setting('document_review_cycle')` — 문서를 다시 점검하는 주기와 종료 예정 안내 일수(경계 계약 4.11).

모든 칸이 필수(기본을 채우지 않음, `retention_policy` 와 같음). DB CHECK(증분 20261225_02)와 범위 · 규칙이 같고 통합 시험이 견준다.
없는 장 이름이나 앞 규칙에 가려 쓰이지 않는 규칙은 모양이 맞아 막지 못한다. 계산은 `rag_shared/review_cycle.py`.
"""
from typing import Annotated

from pydantic import Field, StrictInt, model_validator

from rag_shared.policy.permission import DocType, PolicyModel, _check_unique

Months = Annotated[StrictInt, Field(ge=1, le=120)]


class ReviewCycleRule(PolicyModel):
    doc_types: tuple[DocType, ...]
    chapters: tuple[str, ...]  # 현행 판 머리말의 `chapter_id`. 비우면 그 문서 종류 전체
    months: Months

    @model_validator(mode="after")
    def check_rule(self):
        if not self.doc_types:
            raise ValueError("doc_types must not be empty")
        _check_unique(self.doc_types, "doc_types")
        _check_unique(self.chapters, "chapters")
        if any(not c or c != c.strip() for c in self.chapters):
            raise ValueError("chapters must not be empty or have surrounding whitespace")
        return self


class DocumentReviewCycle(PolicyModel):
    default_months: Months  # 맞는 규칙이 없는 문서
    rules: tuple[ReviewCycleRule, ...]  # 위에서부터 처음 맞는 것
    expiry_notice_days: Annotated[StrictInt, Field(ge=1, le=365)]  # 종료일이 이 안이면 문서 관리의 종료 예정(`flags.expiring`)


DEFAULT_REVIEW_CYCLE = DocumentReviewCycle(
    default_months=6, rules=(ReviewCycleRule(doc_types=("official_policy",), chapters=("ch01",), months=12),), expiry_notice_days=30)
