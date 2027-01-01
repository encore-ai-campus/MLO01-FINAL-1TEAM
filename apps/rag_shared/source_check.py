"""원본 머리말 입력 검사(경계 계약 5.4, 오류 코드는 W1-R4-03A 4.1). 통합 적재 API·데이터 팩 설치가 같은 함수를 부름.

`meta` 는 `version_header.parse_source` 결과(선택 키 기본값이 채워진 값)입니다. 이전 상태가 있어야 아는 검사
(`DOC_ID_CHANGED`·`FRONTMATTER_REMOVED`)와 빈 본문(`EMPTY_BODY`)은 워커와 문서 유입 분기에서 합니다.
"""
import re
from collections.abc import Collection, Iterable, Mapping
from datetime import date, datetime
from typing import Any
from urllib.parse import urlsplit

from rag_shared.upload_formats import HEADER_KEY
from rag_shared.version_header import REPLACES_KEY

_ID_PART = "[A-Z0-9_]+"  # 부서 코드에 밑줄이 들 수 있음(18차 1절 2)
DOC_ID = re.compile(f"{_ID_PART}(?:-{_ID_PART})*")  # 마디를 `-` 로 이음
FORM_DOC_ID = re.compile(f"(IT|STD|BM)-{_ID_PART}-[0-9]{{3,}}")  # 화면이 머리말 없는 새 문서에 직접 넣은 ID 의 형식
DOC_ID_MAX = 64  # document.doc_id VARCHAR(64)(DB 열 폭)
DOC_VERSION_MAX = 32  # document_version.doc_version VARCHAR(32)(DB 열 폭)
CHUNK_ID_MAX = 128  # chunk.chunk_id VARCHAR(128)(DB 열 폭)
TITLE_MAX = 255
SOURCE_ORG_MAX = 128  # document_version.source_org VARCHAR(128)(DB 열 폭)
DEPT_CODE_MAX = 32  # department.dept_code VARCHAR(32)(DB 열 폭)
RULE, TEMPLATE = "official_policy", "standard_template"  # 자사 사규와, 사규가 대신할 수 있는 표준 양식(04 ERD v2.5 89줄, 서비스 기획서 v2.0 69줄 "공식 사규 발행")
DOC_TYPES = (RULE, TEMPLATE, "ojt_guide", "benchmark_reference")
# 머리말 없는 새 문서의 번호 접두사 ← 문서 종류(명세 v0.5 2절, 18차 1절 2). `{접두사}-{소관 부서}-{순번}`
ID_PREFIX = {"official_policy": "IT", "ojt_guide": "IT", "standard_template": "STD", "benchmark_reference": "BM"}
KNOWLEDGE_PACKS = ("base", "it_service", "ecommerce", "benchmark")
CLASSIFICATION_METHODS = ("manual_frontmatter", "auto_dict_rule")
SECURITY_LEVELS = ("A", "B", "C", "D")
WHOLE = {"PUBLIC": "D", "ALL_EMP": "C"}  # 혼자만 쓰는 허용 부서 값 → 짝인 보안 등급
DEPT_LEVELS = tuple(lv for lv in SECURITY_LEVELS if lv not in WHOLE.values())  # 허용 부서가 부서 코드인 등급(A · B)
COMMON_DEPT = "COMMON"  # 전사 공통 표시 코드(받은 사전 데이터의 예약 코드, 계약 값)
NEEDS_EFFECTIVE_FROM = frozenset({"official_policy", "ojt_guide"})  # 사규·OJT 필수
HEADER_REQUIRED = ("doc_id", "title", "doc_type", "knowledge_pack", "source_tier")
REQUIRED = ("doc_id", "title", "doc_type", "knowledge_pack", "dept_owner", "allowed_depts", "source_tier")
OPTIONAL_VALUES = ("security_level", "effective_from", "effective_to", "source_org", "source_url", "required_form_id",
                   "chapter_id", "chapter_name")  # 안 적어도 되는 칸 가운데 목록이 아닌 것
KNOWN_KEYS = frozenset(REQUIRED) | {
    "security_level", "effective_from", "effective_to", "source_org", "source_url", "step_prev", "step_next",
    "required_form_id", "glossary_terms", "chapter_id", "chapter_name",
    "doc_version", "version_status",  # 시드 적재 때만 씀
    "classification_method", "confidence_score", "review_reason",  # 버전 머리말(5.1)을 다시 읽을 때
}


def _blank(v: Any) -> bool:
    return v is None or v == "" or v == []


def is_nonempty_title(v: Any) -> bool:
    """제목 문자열 존재 여부: 문자열이고 앞뒤 공백을 빼면 비어 있지 않음(기존 판 머리말 읽기·폴백 공용)."""
    return isinstance(v, str) and bool(v.strip())


def is_valid_title(v: Any) -> bool:
    """제목 값: `is_nonempty_title` 을 만족하고 `TITLE_MAX` 자 이하."""
    return is_nonempty_title(v) and len(v) <= TITLE_MAX


def is_doc_id(v: Any) -> bool:
    return isinstance(v, str) and len(v) <= DOC_ID_MAX and DOC_ID.fullmatch(v) is not None


def _is_date(v: Any) -> bool:
    if isinstance(v, date) and not isinstance(v, datetime):  # `yaml.safe_load` 가 ISO 날짜를 `date` 로 읽는 경우
        return True
    if not (isinstance(v, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", v)):
        return False
    try:
        date.fromisoformat(v)
    except ValueError:
        return False
    return True


def _is_url(v: Any) -> bool:
    if not isinstance(v, str):
        return False
    try:
        parts = urlsplit(v)
    except ValueError:  # `http://[::1` 처럼 대괄호가 어긋난 주소
        return False
    return parts.scheme in ("http", "https") and bool(parts.netloc)


def _one_of(v: Any, allowed: Collection[str]) -> bool:
    """목록·정수처럼 해시할 수 없는 값이 와도 예외 없이 거짓(집합 조회는 TypeError)."""
    return isinstance(v, str) and v in allowed


def _str_list(v: Any) -> bool:
    return isinstance(v, list) and all(isinstance(x, str) for x in v)


def security_level(meta: Mapping[str, Any], of_document: str | None = None) -> str:
    """머리말 값, 없으면 허용 부서로 추론: `['PUBLIC']` → D, `['ALL_EMP']` → C, 부서 → B. A 는 추론하지 않음(5.4).
    새 판은 추론하지 않고 문서의 지금 등급(`of_document`).
    검사(`validate_source`)를 통과한 머리말에만 씁니다."""
    level = meta.get("security_level")
    if not _blank(level):
        return str(level)
    if of_document is not None:
        return of_document
    depts = meta.get("allowed_depts") or []
    return WHOLE.get(depts[0], "B") if len(depts) == 1 else "B"


def _dept_list(v: Any) -> bool:
    """비어 있지 않은 부서 이름 목록인지(빈 이름 없음)."""
    if not v:
        return False
    return _str_list(v) and all(d.strip() for d in v)


def _grade_fits_depts(grade: str, depts: list[str]) -> bool:
    """등급 · 허용 부서 짝: C · D 는 `WHOLE` 값 하나, A · B 는 `WHOLE` 값 없음."""
    if grade in WHOLE.values():
        return len(depts) == 1 and WHOLE.get(depts[0]) == grade
    return not any(d in WHOLE for d in depts)


def __getattr__(name: str):
    """체인에서 온 옛 이름 `approval_scope_fits` 는 `rag_shared.policy` 로 옮김(계획 4.3). 그 모듈이 이 모듈을 가져오므로 늦게 가져옴."""
    if name == "approval_scope_fits":
        from rag_shared.policy import approval_scope_fits
        return approval_scope_fits
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _check_header_core(meta: Mapping[str, Any]) -> list[str]:
    """부서·ACL 없이 검사하는 핵심 머리말 값(`doc_id`·`title`·`doc_type`·`knowledge_pack`·`source_tier`)."""
    errors: list[str] = []
    bad = lambda key: errors.append(f"DATA:INVALID_VALUE:{key}")  # noqa: E731
    present = lambda key: not _blank(meta.get(key))  # noqa: E731

    if present("doc_id") and not is_doc_id(meta["doc_id"]):
        bad("doc_id")
    if present("title") and not is_valid_title(meta["title"]):
        bad("title")
    if present("doc_type") and not _one_of(meta["doc_type"], DOC_TYPES):
        bad("doc_type")
    if present("knowledge_pack") and not _one_of(meta["knowledge_pack"], KNOWLEDGE_PACKS):
        bad("knowledge_pack")
    tier = meta.get("source_tier")
    if present("source_tier") and (type(tier) is not int or tier not in (1, 2)):
        bad("source_tier")
    return errors


def _check_header_optional(meta: Mapping[str, Any], *, require_effective_from: bool) -> list[str]:
    """부서·ACL 없이 검사하는 선택·보조 머리말 값(시행일·출처·연결 문서·장)."""
    errors: list[str] = []
    bad = lambda key: errors.append(f"DATA:INVALID_VALUE:{key}")  # noqa: E731
    present = lambda key: not _blank(meta.get(key))  # noqa: E731

    if require_effective_from and _one_of(meta.get("doc_type"), NEEDS_EFFECTIVE_FROM) and not present("effective_from"):
        errors.append("DATA:MISSING_FIELD:effective_from")
    for key in ("effective_from", "effective_to"):
        if present(key) and not _is_date(meta[key]):
            bad(key)
    org = meta.get("source_org")
    if present("source_org") and not (isinstance(org, str) and len(org) <= SOURCE_ORG_MAX):
        bad("source_org")
    if present("source_url") and not _is_url(meta["source_url"]):
        bad("source_url")
    for key in ("step_prev", "step_next"):
        val = meta.get(key)
        if val is not None and not (isinstance(val, list) and all(is_doc_id(x) for x in val)):
            bad(key)
    if present("required_form_id") and not is_doc_id(meta["required_form_id"]):
        bad("required_form_id")
    terms = meta.get("glossary_terms")
    if terms is not None and not _str_list(terms):
        bad("glossary_terms")
    for key in ("chapter_id", "chapter_name"):
        if present(key) and not isinstance(meta[key], str):
            bad(key)
    return errors


def validate_header_fields(meta: Mapping[str, Any], *, require_effective_from: bool = False) -> list[str]:
    """부서·ACL 정보 없이 검사할 수 있는 머리말 공통 검사(필수 키 누락 + 값 오류 코드 목록).
    업로드(`validate_source`)와 워커 검수 승인(`_approve_header`)이 같은 기준을 씁니다."""
    return [
        *(f"DATA:MISSING_FIELD:{k}" for k in HEADER_REQUIRED if _blank(meta.get(k))),
        *_check_header_core(meta),
        *_check_header_optional(meta, require_effective_from=require_effective_from),
    ]


def added_depts(depts: Iterable[str], had: Collection[str]) -> list[str]:
    """새로 더하는 열람 부서: 켜져 있어야 함. 이미 든 부서는 꺼졌어도 그대로 둠(서비스 기획서 v2.0 136줄: 새 배정만 막고 기존 문서는 그대로)."""
    return [dept for dept in depts if dept not in (*had, *WHOLE)]


def validate_source(meta: Mapping[str, Any], *, departments: Mapping[str, bool], had: Collection[str] = ()) -> tuple[list[str], list[str]]:
    """(오류, 경고). 오류가 하나라도 있으면 그 원본은 받지 않음. `departments` 는 부서 코드 → 활성 여부(`department`), `had` 는 문서의 지금 열람 부서(새 문서면 빔).
    오류 코드: `DATA:MISSING_FIELD:{키}`·`DATA:INVALID_VALUE:{키}`·`DATA:ALLOWED_DEPTS`·`DATA:UNKNOWN_DEPT`.
    경고: 모르는 키 `WARN:UNKNOWN_KEY:{키}`(무시하고 진행).
    `parse_source` 가 돌려주는 어떤 값(문자열·정수·목록)이 와도 예외를 내지 않고 오류 코드로 돌려줍니다(업로드 입구가 500 이 아니라 422 로 끝나도록)."""
    errors: list[str] = [f"DATA:MISSING_FIELD:{k}" for k in REQUIRED if _blank(meta.get(k))]
    bad = lambda key: errors.append(f"DATA:INVALID_VALUE:{key}")  # noqa: E731
    present = lambda key: not _blank(meta.get(key))  # noqa: E731

    errors.extend(_check_header_core(meta))
    if present("dept_owner"):
        if not isinstance(meta["dept_owner"], str):  # 목록·정수는 부서 코드가 아님
            bad("dept_owner")
        elif not departments.get(meta["dept_owner"]):  # 없는 코드, 폐지된 코드
            errors.append("DATA:UNKNOWN_DEPT")

    depts: Any = meta.get("allowed_depts")
    depts_ok = False
    if present("allowed_depts"):
        if not _str_list(depts) or (len(depts) > 1 and any(d in WHOLE for d in depts)):  # PUBLIC·ALL_EMP 는 혼자만
            errors.append("DATA:ALLOWED_DEPTS")
        elif any(d not in WHOLE and d not in departments for d in depts) or not all(map(departments.get, added_depts(depts, had))):
            errors.append("DATA:UNKNOWN_DEPT")
        else:
            depts_ok = True

    level = meta.get("security_level")
    if present("security_level"):
        if level not in SECURITY_LEVELS:
            bad("security_level")
        elif depts_ok and not _grade_fits_depts(level, depts):  # 짝: C ↔ ALL_EMP, D ↔ PUBLIC, A·B 는 부서 목록
            bad("security_level")

    errors.extend(_check_header_optional(meta, require_effective_from=True))
    # 안 적은 것은 없음과 빈 글자뿐. 빈 목록을 안 적은 것으로 보면 틀린 값을 짐작으로 채우게 됨
    errors.extend(f"DATA:INVALID_VALUE:{k}" for k in OPTIONAL_VALUES if meta.get(k) == [] and f"DATA:MISSING_FIELD:{k}" not in errors)
    for key in (HEADER_KEY, REPLACES_KEY):  # 서버만 적는 칸
        if key in meta:
            bad(key)

    warnings = [f"WARN:UNKNOWN_KEY:{k}" for k in meta if k not in KNOWN_KEYS]
    return errors, warnings
