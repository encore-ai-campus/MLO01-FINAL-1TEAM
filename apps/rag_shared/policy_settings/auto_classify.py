"""`system_setting('auto_classify')` — 옮겨 오는 문서를 저절로 분류할 때의 기준(04 ERD v2.1 64 · 65 · 701줄). 이관 명령을 부를 때마다 읽음.

`sensitive_share` · `hold_dept` 와 낱말 셋은 원문 없음. 보류할 부서에 직원이 없는지는 저장하는 쪽이 봄(`policy_names`).
모든 칸이 필수(기본을 채우지 않음). DB CHECK(증분 20261231_06)와 판정이 같고 통합 시험이 견준다.
"""
from typing import Annotated

from pydantic import AfterValidator, BeforeValidator, Field

from rag_shared.policy.who import DeptCode, PolicyModel
from rag_shared.source_check import COMMON_DEPT, WHOLE
from rag_shared.upload_formats import MARKDOWN, FormatName


def _number(value: object) -> object:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError("must be a number")
    return value


def _department(code: str) -> str:
    if code == "*" or code in WHOLE:  # 부서가 아니라 범위를 뜻하는 말: 보류한 문서가 모두에게 열림
        raise ValueError("must be a department")
    return code


def _word(word: str) -> str:
    if word != word.strip():
        raise ValueError("must not start or end with a space")
    return word


def _distinct(values: tuple[str, ...]) -> tuple[str, ...]:
    if len(set(values)) != len(values):
        raise ValueError("must not contain duplicate values")
    return values


Share = Annotated[float, BeforeValidator(_number)]
Department = Annotated[DeptCode, AfterValidator(_department)]
Word = Annotated[str, Field(min_length=2, max_length=40), AfterValidator(_word)]
Words = Annotated[tuple[Word, ...], Field(max_length=50), AfterValidator(_distinct)]


class AutoClassifyPolicy(PolicyModel):
    min_confidence: Annotated[Share, Field(ge=0.5, le=1)]  # 이보다 낮으면 보류
    sensitive_depts: Annotated[tuple[Department, ...], Field(max_length=50), AfterValidator(_distinct)]  # 이 부서의 문서는 늘 보류
    sensitive_share: Annotated[Share, Field(ge=0, le=1)]  # 다른 부서 문서라도 이 부서들의 말이 이만큼 섞이면 보류
    publish_formats: Annotated[tuple[FormatName, ...], AfterValidator(_distinct)]  # 분명한 문서를 검수 없이 게시할 형식. 비면 모두 검수를 기다림
    hold_dept: Department  # 보류한 문서를 두는 부서. 부서를 정할 때까지 그 부서 직원에게 보이므로 직원이 없어야 함
    hold_words: Words  # 하나라도 있으면 보류
    rule_title_words: Words  # 제목이 이 말로 끝나면 사규
    form_title_words: Words  # 제목에 이 말이 있으면 양식


DEFAULT_AUTO_CLASSIFY = AutoClassifyPolicy(min_confidence=0.60, sensitive_depts=("HR", "FIN"), sensitive_share=0.20, publish_formats=(MARKDOWN,),
                                           hold_dept=COMMON_DEPT, hold_words=("정리해고", "기밀", "대외비", "비공개"),
                                           rule_title_words=("규정", "규칙", "세칙", "내규", "지침"), form_title_words=("양식", "서식", "신청서"))
