"""공통 응답·오류 모양(약속서 00 3·4절)과 검색·답변이 같이 쓰는 카드·배지."""
import re
import uuid
from datetime import UTC, date, datetime
from typing import Annotated, Literal

from fastapi import Request
from pydantic import AfterValidator, BaseModel, ConfigDict, Field

from rag_api.knowledge_engine.types import DiscoverHint
from rag_shared.current_version import KST
from rag_shared.errors import ApiError  # noqa: F401  다시 내보냄(서버 코드는 이 경로로 씀)
from rag_shared.source_check import DOC_TYPES  # 단일 출처(search 계약도 이 경로로 다시 내보낸 값을 씀)

# 요청의 문자열 입력. PostgreSQL text 는 NUL 을 받지 않아(그대로 넘기면 500) 계약에서 422 로 막음
PgText = Annotated[str, Field(pattern=r"^[^\x00]*$")]


# 값 목록을 Swagger 에만 보임(약속서 00 3 · 5절). 응답 검증은 넓은 타입 그대로 — 예상 밖 값이 와도 500 이 되지 않게(D9)
DocTypeOut = Annotated[str, Field(json_schema_extra={"enum": list(DOC_TYPES)})]
SourceTier = Annotated[int, Field(json_schema_extra={"enum": [1, 2]})]
ReasonCode = Annotated[str, Field(json_schema_extra={"enum": ["EMBEDDING_UNAVAILABLE", "LLM_UNAVAILABLE", "LLM_TIMEOUT", "LLM_SATURATED"]})]


class Status(BaseModel):
    complete: bool = True
    is_fallback: bool = False
    reason_codes: list[ReasonCode] = []


_PREFIXES = (("/api/v1/auth", "auth"), ("/api/v1/departments", "auth"), ("/admin/v1", "adm"),
             ("/api/v1/search/archive", "arch"), ("/api/v1/search", "srch"), ("/api/v1/qa", "qa"),
             ("/api/v1/ojt", "ojt"), ("/api/v1/documents", "doc"), ("/api/v1/laws", "law"), ("/api/v1/capture", "cap"))


def trace_id(request: Request) -> str:
    """요청마다 하나. 경로별 접두사와 무작위 값."""
    if not hasattr(request.state, "trace_id"):
        prefix = next((p for path, p in _PREFIXES if request.url.path.startswith(path)), "req")
        request.state.trace_id = f"{prefix}-{uuid.uuid4().hex}"
    return request.state.trace_id


TraceId = Annotated[str, Field(pattern=r"^[a-z]{1,8}-[0-9a-f]{32}$")]  # 위 `trace_id` 의 모양. DB CHECK(증분 20261226_04)와 같음


def csv_choices(allowed: tuple[str, ...]) -> AfterValidator:
    """쉼표로 구분한 쿼리 목록. 모두 `allowed` 안이어야 하고, 앞뒤 공백을 떼고 중복은 접음."""
    def check(value: str) -> str:
        parts = [part.strip() for part in value.split(",")]
        if any(part not in allowed for part in parts):
            raise ValueError("허용된 값을 쉼표로 구분해 입력하세요.")
        return ",".join(dict.fromkeys(parts))
    return AfterValidator(check)


def calendar_date(value, name: str) -> date | None:
    """기준일 한 칸의 검증 앞 단계: `YYYY-MM-DD` 글만(pydantic 은 초 단위 숫자나 시각이 붙은 글도 받음)."""
    if value is None:
        return None
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise ValueError(f"{name} must be YYYY-MM-DD")
    return date.fromisoformat(value)


def cursor_stamp(at: datetime) -> str:
    """커서에 넣는 시각 글. 한국 시각 마이크로초까지, 시간대 표기 없음(`+` 는 URL 에서 빈칸으로 읽힐 수 있음).
    되읽은 커서를 다시 만들어 같은지 비교."""
    return at.astimezone(KST).replace(tzinfo=None).isoformat(timespec="microseconds")


def cursor_time(stamp: str) -> datetime:
    """`cursor_stamp` 를 되읽음: 시간대 표기가 없는 글만 받아 한국 시각으로. 아니면 ValueError, UTC 로 못 바꾸면 OverflowError."""
    at = datetime.fromisoformat(stamp)
    if at.tzinfo is not None:
        raise ValueError("cursor time must not carry an offset")
    at = at.replace(tzinfo=KST)
    at.astimezone(UTC)  # 0001-01-01 09시 전은 asyncpg 가 TIMESTAMPTZ 로 못 보냄(DB 전 422)
    return at


def page_cursor(page: str, at: datetime, key: uuid.UUID) -> str:
    """열쇠 커서 `<page>|<cursor_stamp>|<UUID>`. `page` 는 목록 · 정렬 · 거름이라 다른 쪽의 커서는 `page_key` 가 받지 않음."""
    return f"{page}|{cursor_stamp(at)}|{key}"


def page_key(cursor: str | None, page: str) -> tuple[datetime, uuid.UUID] | None:
    """`page_cursor` 를 되읽음. 다시 만들어 같지 않으면(모양 · `page` · 날짜 범위) DB 전에 422."""
    if cursor is None:
        return None
    try:
        _, stamp, identifier = cursor.split("|")
        at, key = cursor_time(stamp), uuid.UUID(identifier)
        if page_cursor(page, at, key) == cursor:
            return at, key
    except (ValueError, OverflowError):
        pass
    raise ApiError(422, "VALIDATION_FAILED", "cursor가 올바르지 않습니다.")


def version_badge(effective_from: date, today: date, *, stale: bool = False) -> Literal["scheduled", "unverified"] | None:
    """시행일이 오늘(한국 날짜)보다 뒤면 시행 예정(약속서 03A·03B 5-08). 아니면 낡은 문서(`stale`)면 unverified.
    값은 하나만 나가므로 scheduled 가 앞섬(경계 계약 4.11)."""
    if effective_from > today:
        return "scheduled"
    return "unverified" if stale else None


class DiscoverableNotice(BaseModel):
    """존재 공개 안내 카드(약속서 03A 4절, 03B 3.3 은 같은 카드)."""
    kind: Literal["discoverable"]
    title: str
    dept_owner: str
    dept_name: str
    text: str


class RelatedLaw(BaseModel):
    """관련 법령(참고) 한 건(search_documents.md 3절, qa_answer.md 3절, 경계 계약 4.15). 점수는 담지 않음.
    엔진의 같은 이름 dataclass 를 그대로 받음(from_attributes)."""
    model_config = ConfigDict(from_attributes=True)
    doc_code: str
    title: str
    law_version: str
    section_path: str
    text: str
    effective_from: date


def discoverable_notices(hints: list[DiscoverHint], departments: dict[str, str], template: str) -> list[DiscoverableNotice]:
    """엔진의 DiscoverHint 를 카드로. 부서 이름은 활성 팩 표시 이름(약속서 00 5절), 문구는 회사 설정 `answer_texts.cooperation_request`."""
    cards = []
    for h in hints:
        name = departments.get(h.dept_owner, h.dept_name)
        cards.append(DiscoverableNotice(kind="discoverable", title=h.title, dept_owner=h.dept_owner, dept_name=name,
                                        text=template.format(dept_name=name, dept_owner=h.dept_owner)))
    return cards
