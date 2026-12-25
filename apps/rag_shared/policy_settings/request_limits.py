"""`system_setting('request_limits')` — 회사가 정하는 요청 한도, `system_setting('qa_history')` — 답변에 앞 대화를 쓰는 방법.

두 키 모두 모든 칸이 필수(기본을 채우지 않음, `retention_policy` 와 같음): 한 칸만 보내 나머지가 기본으로 돌아가지 않게.
범위의 끝은 기술 이유가 있는 것만 적고, 나머지는 DB 검사 함수 `fn_setting_is_int` 가 받는 자릿수까지다. DB CHECK
(증분 20261225_01)와 범위 · 규칙이 같고 통합 시험이 견준다. 문서 ID 폭 같은 형식은 정책이 아니라 `source_check` 상수.
"""
from datetime import date
from typing import Annotated, Literal

from pydantic import Field, StrictBool, StrictInt, model_validator

from rag_shared.workflow_policy import PolicyModel

INT_MAX = 999_999_999  # fn_setting_is_int 는 9자리까지
# 본문은 앱이 메모리에 다 올려 끝을 둠(앞단 프록시와 맞춤). 하한은 이 설정을 고치는 PUT 본문이 막히지 않는 크기
BODY_MIN, BODY_MAX = 16_384, 1_048_576
UPLOAD_MAX = 20_971_520
CALENDAR_DAYS = (date.max - date.min).days + 1  # 달력 전체. 더 길면 timedelta 가 넘침
CANONICAL_TERM_MAX = 128  # ontology_concept.canonical_term VARCHAR(128)(DB 열 폭)

Limit = Annotated[StrictInt, Field(ge=1, le=INT_MAX)]
Count = Annotated[StrictInt, Field(ge=0, le=INT_MAX)]

# 앞 칸 ≤ 뒤 칸. 어기면 쪽 크기를 안 적은 요청 · 추천 질문 · 이어지는 질문이 스스로 거부됨
ORDERED = (
    ("search_limit_default", "search_limit_max"),
    ("archive_limit_default", "archive_limit_max"),
    ("feedback_review_limit_default", "feedback_review_limit_max"),
    ("audit_limit_default", "audit_limit_max"),
    ("concept_candidate_limit_default", "concept_candidate_limit_max"),
    ("ojt_public_questions_min", "ojt_public_questions_max"),
    ("ojt_question_max_chars", "qa_question_max_chars"),
    ("qa_question_max_chars", "qa_previous_query_max_chars"),
    ("qa_question_max_chars", "qa_history_item_max_chars"),
)


class RequestLimitsPolicy(PolicyModel):
    max_body_bytes: Annotated[StrictInt, Field(ge=BODY_MIN, le=BODY_MAX)]
    upload_max_bytes: Annotated[StrictInt, Field(ge=1, le=UPLOAD_MAX)]
    search_query_max_chars: Limit
    search_dept_filter_max_items: Limit
    search_limit_default: Limit
    search_limit_max: Limit
    archive_limit_default: Limit
    archive_limit_max: Limit
    qa_question_max_chars: Limit
    qa_previous_query_max_chars: Limit
    qa_history_max_turns: Limit
    qa_history_item_max_chars: Limit
    qa_doc_ids_max_items: Limit
    feedback_answer_max_chars: Limit
    feedback_comment_max_chars: Limit
    feedback_cited_chunk_ids_max_items: Limit
    feedback_review_limit_default: Limit
    feedback_review_limit_max: Limit
    ojt_dept_questions_max: Limit
    ojt_public_questions_min: Count
    ojt_public_questions_max: Count
    ojt_question_max_chars: Limit
    reason_max_chars: Limit
    audit_limit_default: Limit
    audit_limit_max: Limit
    audit_range_max_days: Annotated[StrictInt, Field(ge=1, le=CALENDAR_DAYS)]
    audit_export_max_rows: Limit
    concept_term_max_chars: Annotated[StrictInt, Field(ge=1, le=CANONICAL_TERM_MAX)]
    concept_synonyms_max_items: Limit
    concept_description_max_chars: Limit
    concept_query_max_chars: Limit
    concept_candidate_limit_default: Limit
    concept_candidate_limit_max: Limit
    document_query_max_chars: Limit

    @model_validator(mode="after")
    def check_order(self):
        broken = [f"{low} must not exceed {high}" for low, high in ORDERED if getattr(self, low) > getattr(self, high)]
        if broken:
            raise ValueError("; ".join(broken) + "; change them together")
        return self


class QaHistoryPolicy(PolicyModel):
    prompt_turns: Count  # 답변 프롬프트에 넣는 앞 대화의 턴 수(0 이면 넣지 않음)
    include_assistant: StrictBool  # 앞 답변(assistant 턴)도 넣을지. 외부 LLM 에는 이 값과 관계없이 사용자 턴만
    rewrite_mode: Literal["always", "heuristic", "off"]  # 이어지는 질문을 단독 질문으로 다시 쓰기


DEFAULT_REQUEST_LIMITS = RequestLimitsPolicy(
    max_body_bytes=65_536, upload_max_bytes=2_097_152,
    search_query_max_chars=200, search_dept_filter_max_items=10, search_limit_default=10, search_limit_max=30,
    archive_limit_default=20, archive_limit_max=50,
    qa_question_max_chars=500, qa_previous_query_max_chars=500, qa_history_max_turns=6, qa_history_item_max_chars=500,
    qa_doc_ids_max_items=10,
    feedback_answer_max_chars=8000, feedback_comment_max_chars=1000, feedback_cited_chunk_ids_max_items=20,
    feedback_review_limit_default=50, feedback_review_limit_max=200,
    ojt_dept_questions_max=10, ojt_public_questions_min=3, ojt_public_questions_max=5, ojt_question_max_chars=500,
    reason_max_chars=200,
    audit_limit_default=100, audit_limit_max=500, audit_range_max_days=366, audit_export_max_rows=100_000,
    concept_term_max_chars=128, concept_synonyms_max_items=50, concept_description_max_chars=2000,
    concept_query_max_chars=100, concept_candidate_limit_default=50, concept_candidate_limit_max=200,
    document_query_max_chars=100,
)
DEFAULT_QA_HISTORY = QaHistoryPolicy(prompt_turns=4, include_assistant=True, rewrite_mode="always")
