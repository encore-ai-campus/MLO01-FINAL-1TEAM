"""원본 머리말 입력 검사(경계 계약 5.4, 오류 코드는 W1-R4-03A 4.1). 통합 적재 API·데이터 팩 설치가 같은 함수를 부름.

`meta` 는 `version_header.parse_source` 결과(선택 키 기본값이 채워진 값)입니다. 이전 상태가 있어야 아는 검사
(`DOC_ID_CHANGED`·`FRONTMATTER_REMOVED`·`DUPLICATE_DOC_ID`)와 빈 본문(`EMPTY_BODY`)은 문서 유입 분기에서 합니다.
"""
import re
from collections.abc import Collection, Mapping
from datetime import date, datetime
from typing import Any
from urllib.parse import urlsplit

DOC_ID = re.compile(r"[A-Z0-9]+(?:-[A-Z0-9]+)*")  # 영문 대문자·숫자를 `-` 로 이음
DOC_ID_MAX = 64
TITLE_MAX = 255
DOC_TYPES = ("official_policy", "standard_template", "ojt_guide", "benchmark_reference")
KNOWLEDGE_PACKS = ("base", "it_service", "ecommerce", "benchmark")
CLASSIFICATION_METHODS = ("manual_frontmatter", "auto_dict_rule")
SECURITY_LEVELS = ("A", "B", "C", "D")
WHOLE = {"PUBLIC": "D", "ALL_EMP": "C"}  # 혼자만 쓰는 허용 부서 값 → 짝인 보안 등급
NEEDS_EFFECTIVE_FROM = frozenset({"official_policy", "ojt_guide"})  # 사규·OJT 필수
HEADER_REQUIRED = ("doc_id", "title", "doc_type", "knowledge_pack", "source_tier")
REQUIRED = ("doc_id", "title", "doc_type", "knowledge_pack", "dept_owner", "allowed_depts", "source_tier")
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


def _is_doc_id(v: Any) -> bool:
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


def security_level(meta: Mapping[str, Any]) -> str:
    """머리말 값, 없으면 허용 부서로 추론: `['PUBLIC']` → D, `['ALL_EMP']` → C, 부서 → B. A 는 추론하지 않음(5.4).
    검사(`validate_source`)를 통과한 머리말에만 씁니다."""
    level = meta.get("security_level")
    if not _blank(level):
        return str(level)
    depts = meta.get("allowed_depts") or []
    return WHOLE.get(depts[0], "B") if len(depts) == 1 else "B"


def _dept_list(v: Any) -> bool:
    """비어 있지 않은 부서 이름 목록인지(빈 이름 없음)."""
    if not v:
        return False
    return _str_list(v) and all(d.strip() for d in v)


def _grade_fits_depts(grade: str, depts: list[str]) -> bool:
    """등급 · 허용 부서 짝: C · D 는 `WHOLE` 값 하나, A · B 는 `WHOLE` 값 없음."""
    if grade in ("C", "D"):
        return len(depts) == 1 and WHOLE.get(depts[0]) == grade
    return not any(d in WHOLE for d in depts)


def approval_scope_fits(doc: Mapping[str, Any], head: Mapping[str, Any]) -> bool:
    """승인하면 게시될 문서 현행 열람 값이 대기 판 머리말이 허용한 범위 안인지. 값이 없거나 읽을 수 없으면 거짓(닫힘).

    등급은 D > C > B > A(B 는 모든 ADMIN, A 는 허용 부서 ADMIN 만), 부서는 집합으로 견줌(순서 무시)."""
    pending, published = head.get("allowed_depts"), doc.get("allowed_depts")
    if not (_dept_list(pending) and _dept_list(published)):
        return False
    level, current = head.get("security_level"), doc.get("security_level")
    if not (_one_of(level, SECURITY_LEVELS) and _one_of(current, SECURITY_LEVELS)):
        return False
    if not (_grade_fits_depts(level, pending) and _grade_fits_depts(current, published)):
        return False
    if level == "D":
        return True
    if level == "C":
        return current != "D"
    return current in ("A", level) and set(published).issubset(pending)


def _check_header_core(meta: Mapping[str, Any]) -> list[str]:
    """부서·ACL 없이 검사하는 핵심 머리말 값(`doc_id`·`title`·`doc_type`·`knowledge_pack`·`source_tier`)."""
    errors: list[str] = []
    bad = lambda key: errors.append(f"DATA:INVALID_VALUE:{key}")  # noqa: E731
    present = lambda key: not _blank(meta.get(key))  # noqa: E731

    if present("doc_id") and not _is_doc_id(meta["doc_id"]):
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
    if present("source_org") and not isinstance(meta["source_org"], str):
        bad("source_org")
    if present("source_url") and not _is_url(meta["source_url"]):
        bad("source_url")
    for key in ("step_prev", "step_next"):
        val = meta.get(key)
        if val is not None and not (isinstance(val, list) and all(_is_doc_id(x) for x in val)):
            bad(key)
    if present("required_form_id") and not _is_doc_id(meta["required_form_id"]):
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


def validate_source(meta: Mapping[str, Any], *, departments: Mapping[str, bool]) -> tuple[list[str], list[str]]:
    """(오류, 경고). 오류가 하나라도 있으면 그 원본은 받지 않음. `departments` 는 부서 코드 → 활성 여부(`department`).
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
        elif any(d not in WHOLE and d not in departments for d in depts):
            errors.append("DATA:UNKNOWN_DEPT")
        else:
            depts_ok = True

    level = meta.get("security_level")
    if present("security_level"):
        if level not in SECURITY_LEVELS:
            bad("security_level")
        elif depts_ok:  # 짝: C ↔ ALL_EMP, D ↔ PUBLIC, A·B 는 부서 목록
            whole = WHOLE.get(depts[0]) if len(depts) == 1 else None
            if (level in ("C", "D")) != (whole is not None) or (whole is not None and whole != level):
                bad("security_level")

    errors.extend(_check_header_optional(meta, require_effective_from=True))

    warnings = [f"WARN:UNKNOWN_KEY:{k}" for k in meta if k not in KNOWN_KEYS]
    return errors, warnings
