"""용어 사전에 넣을 값의 꼴과 글자 정리(ontology_concepts.md 3.2). APP 의 추가 · 승인과 PIPE 의 후보 추출이 같은 것을 씀.

모양(타입 · 값 목록 · 모르는 필드)은 pydantic 이 막고, 글자 정리(앞뒤 공백 · NFC · 제어 문자 · 길이 · ID 모양)는 `cleaned` 가 `error.field` 를 붙인 422 로 막음.
"""
import re
import unicodedata
from collections.abc import Callable
from typing import Literal

from pydantic import BaseModel, ConfigDict

from rag_shared.errors import ApiError
from rag_shared.policy_settings import DEFAULTS
from rag_shared.policy_settings.ontology_policy import TermType  # DB CHECK 계약 값, 설정 검증과 한 곳
from rag_shared.policy_settings.request_limits import RequestLimitsPolicy
from rag_shared.source_check import COMMON_DEPT, DEPT_CODE_MAX, DOC_ID_MAX

CONCEPT_ID = re.compile(r"[A-Z0-9][A-Z0-9-]{0,63}")  # ontology_concept.concept_id VARCHAR(64)
_CREATE_DEFAULTS = DEFAULTS["ontology_policy"].create_defaults

Pack = Literal["base", "it_service", "ecommerce", "benchmark"]
ConceptLevel = Literal["B", "C", "D"]  # A급은 사전에 넣지 않음(DB CHECK)


def invalid(field: str, message: str) -> ApiError:
    return ApiError(422, "VALIDATION_FAILED", f"{field}: {message}", {"field": field})


def clean_text(field: str, value: str, max_chars: int) -> str:
    text = unicodedata.normalize("NFC", value.strip())
    # Cs(짝 없는 서로게이트)는 UTF-8 로 못 보내 DB 에서 500 이 됨
    if not 0 < len(text) <= max_chars or any(unicodedata.category(ch) in ("Cc", "Cs") for ch in text):
        raise invalid(field, f"앞뒤 공백을 뺀 1~{max_chars}자, 제어 문자 · 깨진 글자 없이 보내세요.")
    return text


def _texts(field: str, values: list[str], max_chars: int, max_items: int | None = None) -> list[str]:
    if max_items is not None and len(values) > max_items:
        raise invalid(field, f"{max_items}개 이하로 보내세요.")
    return list(dict.fromkeys(clean_text(field, v, max_chars) for v in values))


def _concept_id(value: str) -> str:
    text = clean_text("concept_id", value, 64)
    if not CONCEPT_ID.fullmatch(text):
        raise invalid("concept_id", "영문 대문자 · 숫자 · '-' 로, 대문자나 숫자로 시작해 64자 이하로 보내세요.")
    return text


_CLEAN: dict[str, Callable] = {
    "concept_id": lambda v, limits: _concept_id(v),
    "canonical_term": lambda v, limits: clean_text("canonical_term", v, limits.concept_term_max_chars),
    "description": lambda v, limits: clean_text("description", v, limits.concept_description_max_chars),
    "dept_owner": lambda v, limits: clean_text("dept_owner", v, DEPT_CODE_MAX),
    "synonyms": lambda v, limits: _texts("synonyms", v, limits.concept_term_max_chars, limits.concept_synonyms_max_items),
    "related_doc_ids": lambda v, limits: _texts("related_doc_ids", v, DOC_ID_MAX),
    "allowed_depts": lambda v, limits: _texts("allowed_depts", v, DEPT_CODE_MAX),
}


def cleaned(fields: dict, limits: RequestLimitsPolicy) -> dict:
    """보낸 필드의 글자를 정리(명세 3.2 1번). 동의어 · 관련 문서 · 열람 부서는 순서를 지켜 중복을 뺌. None 은 그대로(보내지 않은 값)."""
    return {name: value if value is None or name not in _CLEAN else _CLEAN[name](value, limits) for name, value in fields.items()}


class ConceptCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    concept_id: str
    canonical_term: str
    description: str
    synonyms: list[str] = []
    term_type: TermType = _CREATE_DEFAULTS.term_type  # 빠지면 요청 때 설정 값(OpenAPI 표시는 기동 때 기본값)
    dept_owner: str = COMMON_DEPT
    related_doc_ids: list[str] = []
    knowledge_pack: Pack = "base"
    security_level: ConceptLevel = _CREATE_DEFAULTS.security_level
    allowed_depts: list[str] | None = None  # C · D 는 서버가 채움, B 는 필수
