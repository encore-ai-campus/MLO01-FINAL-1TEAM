"""용어 사전 관리 API 요청 · 응답 모델과 입력 정리(ontology_concepts.md 2 · 3절, 9경로 계획 C절).

모양(타입 · 값 목록 · 모르는 필드)은 pydantic 이 막고, 글자 정리(앞뒤 공백 · NFC · 제어 문자 · 길이 · ID 모양)는 `cleaned` 가
`error.field` 를 붙인 422 로 막습니다(명세 3.2 "입력 검사"). PATCH 모델의 필드는 기본값이 None 이지만 타입은 None 을 받지 않아
`null` 을 보내면 422(`dept_owner` 를 비울 수 없음, 명세 3.2 4번).
"""
import re
import unicodedata
from collections.abc import Callable
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from rag_api.contracts.common import PgText
from rag_api.contracts.documents_admin import OptionalReason
from rag_shared.errors import ApiError
from rag_shared.limit_settings import request_limit
from rag_shared.policy_settings import DEFAULTS
from rag_shared.policy_settings.ontology_policy import TermType  # DB CHECK 계약 값, 설정 검증과 한 곳
from rag_shared.source_check import COMMON_DEPT

CONCEPT_ID = re.compile(r"[A-Z0-9][A-Z0-9-]{0,63}")  # ontology_concept.concept_id VARCHAR(64)
DEPT_CODE_MAX = 32  # department.dept_code VARCHAR(32)
# 옛 배포 YAML 에 없으면 None: 기동은 하고 사전 경로만 503(admin_ontology.require_concept_admin)
TERM_MAX = request_limit("concept_term_max_chars", required=False)
SYNONYMS_MAX = request_limit("concept_synonyms_max_items", required=False)
DESCRIPTION_MAX = request_limit("concept_description_max_chars", required=False)
QUERY_MAX = request_limit("concept_query_max_chars", required=False)
LIMITS_READY = None not in (TERM_MAX, SYNONYMS_MAX, DESCRIPTION_MAX, QUERY_MAX)
DOC_ID_MAX = request_limit("doc_id_max_chars")
_CREATE_DEFAULTS = DEFAULTS["ontology_policy"].create_defaults

Pack = Literal["base", "it_service", "ecommerce", "benchmark"]
ConceptLevel = Literal["B", "C", "D"]  # A급은 사전에 넣지 않음(DB CHECK)
ConceptStatus = Literal["candidate", "approved", "revoked"]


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
    "concept_id": _concept_id,
    "canonical_term": lambda v: clean_text("canonical_term", v, TERM_MAX),
    "description": lambda v: clean_text("description", v, DESCRIPTION_MAX),
    "dept_owner": lambda v: clean_text("dept_owner", v, DEPT_CODE_MAX),
    "synonyms": lambda v: _texts("synonyms", v, TERM_MAX, SYNONYMS_MAX),
    "related_doc_ids": lambda v: _texts("related_doc_ids", v, DOC_ID_MAX),
    "allowed_depts": lambda v: _texts("allowed_depts", v, DEPT_CODE_MAX),
}


def cleaned(fields: dict) -> dict:
    """보낸 필드의 글자를 정리(명세 3.2 1번). 동의어 · 관련 문서 · 열람 부서는 순서를 지켜 중복을 뺌. None 은 그대로(보내지 않은 값)."""
    return {name: value if value is None or name not in _CLEAN else _CLEAN[name](value) for name, value in fields.items()}


def term_key(term: str) -> str:
    """표기 충돌 비교 열쇠: 공백 · 대소문자 무시(명세 3.2 충돌)."""
    return "".join(term.split()).casefold()


# --- 요청 -----------------------------------------------------------------------------------------------------


class ConceptListQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: ConceptStatus | None = None
    knowledge_pack: Pack | None = None
    q: Annotated[PgText, Field(max_length=QUERY_MAX)] | None = None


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


class ConceptUpdateRequest(BaseModel):
    """보낸 필드만 바꿈(`model_dump(exclude_unset=True)`). 그 밖의 필드는 422(명세 3.3)."""
    model_config = ConfigDict(extra="forbid")
    canonical_term: str = None
    description: str = None
    synonyms: list[str] = None
    term_type: TermType = None
    dept_owner: str = None
    related_doc_ids: list[str] = None
    knowledge_pack: Pack = None
    security_level: ConceptLevel = None
    allowed_depts: list[str] = None


class ConceptRevokeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: OptionalReason = None


# --- 응답 -----------------------------------------------------------------------------------------------------


class Concept(BaseModel):
    concept_id: str
    canonical_term: str
    synonyms: list[str]
    description: str
    term_type: str
    dept_owner: str
    related_doc_ids: list[str]  # 요청자가 못 보는 A급 문서 ID 는 뺌(22차 회신)
    knowledge_pack: str
    security_level: str
    allowed_depts: list[str]
    status: str
    is_active: bool
    source_type: str
    source_doc_id: str | None
    dict_version: str


class ConceptListResponse(BaseModel):
    concepts: list[Concept]
    trace_id: str


class ConceptResponse(Concept):
    warnings: list[str] = Field(default_factory=list)
    trace_id: str
