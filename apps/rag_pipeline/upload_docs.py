"""접수 API 의 응답 모델과 Swagger 글. 하는 일은 `ingestion`."""
from typing import Literal

from pydantic import BaseModel, Field

from rag_pipeline.convert.guides import ERRORS_TEXT
from rag_shared.errors import ACCOUNT_403, ErrorDetail, error_responses
from rag_shared.policy_settings import DEFAULTS
from rag_shared.policy_settings.input_pii_policy import pii_phrase
from rag_shared.source_check import ID_PREFIX, SOURCE_ORG_MAX
from rag_shared.upload_formats import FORMATS, FormatName, shown


# 응답 모델(Swagger · 응답 검사). 필드 순서는 지금 내는 JSON 순서 그대로(약속서 03E 3 · 4.1 · 5절)
class Accepted(BaseModel):
    job_id: str
    status: Literal["accepted"]
    doc_id: str
    status_url: str
    events_url: str
    warnings: list[str] = Field(description="접수 시 확정한 경고 코드. 모르는 머리말 키는 WARN:UNKNOWN_KEY:redacted로 표시합니다.")
    trace_id: str


class JobView(BaseModel):
    """Job.view() 와 같은 필드 · 순서. trace_id 는 그 작업을 접수한 요청의 값(DB 열은 null 을 허용)."""
    job_id: str
    doc_id: str
    status: Literal["accepted", "processing", "published", "pending_review", "rejected", "skipped", "failed"]
    doc_version: str | None
    version_id: str | None
    queue_position: int | None = Field(description="앞에 기다리는 작업의 수. 바꿀 문서(Word · 한글 · PDF)는 하나씩 처리해, 그 밖의 작업은 앞의 문서들을 세지 않음")
    errors: list[str] = Field(description=ERRORS_TEXT)
    warnings: list[str] = Field(description="접수 때의 경고와, 문서를 글로 바꾼 판이면 변환 경고"
                                "(`WARN:CONVERT_{이름}:{개수}`, 쪽을 알면 뒤에 `:p3,p5-7`). "
                                "걸린 개인정보는 종류와 개수만: `WARN:CONVERT_PII_{종류}:{개수}`(쪽이 있으면 그림에서 숫자를 잘못 읽어 자리를 짚지 못한 것), `WARN:SALARY_HIDDEN:{개수}` 는 특정 사람의 급여로 찾은 자리의 수, "
                                "`WARN:SALARY_LEFT:{개수}` 는 누구의 것인지 모르는 급여가 있는 절의 수. 하나라도 있으면 올린 사람이 누구든 검수 대기가 됨. "
                                "`WARN:CONVERT_SCANNED_PAGE`(그림에서 읽은 쪽)나 `WARN:CONVERT_OCR_LAYER`(스캔한 그림에 입힌 글자)가 있어도 늘 검수 대기이고, `STAMP`(도장에 가린 글) · `MAYBE_TABLE`(자리로 세운 표) · `CHART_READ`(그래프에서 읽은 값)의 쪽을 원본과 견줌. "
                                "`WARN:DEPT_OWNER_DIFF` · `WARN:CHANGED_SINCE_IMPORT` 는 이관한 문서의 새 판이 검수로 간 까닭(다시 분류한 부서가 다름 · 이관한 뒤 사람이 바꿈). "
                                "`WARN:REPLACES_TAKEN` 은 양식을 다른 사규가 먼저 대신해 이어지지 않았음. 없으면 빈 배열입니다.")
    accepted_at: str
    finished_at: str | None
    trace_id: str | None
    source_format: FormatName | None = Field(description="올린 파일의 형식. `md` 가 아니면 서버가 글로 바꾼 판이라 검수 대기 · 반려일 때 "
                                                         "바뀐 글을 받을 수 있음. 접수를 마치지 못한 작업은 null")
    reject_reason: str | None = Field(description="`rejected` 일 때 검수자가 적은 반려 사유. 올린 본인이 그 문서를 지금도 볼 수 있을 때만 "
                                                  "주고, 더 새 판이 게시되어 반려된 판은 사유가 없음. 그 밖에는 null")


class IssuesDetail(ErrorDetail):
    """입력 · 머리말 검사 오류의 `error`: 공통 필드 + 경계 계약 5.4 오류 코드 목록(약속서 03E 5절)."""
    issues: list[str] = []


class IssuesError(BaseModel):
    error: IssuesDetail


_TEXT = {"type": "string"}
# Swagger 글은 경로 등록 때 굳으므로 기본값 기준(계획 1.1 D2). 실제 400 문구는 요청 때 값
_PII_BLOCK_TEXT = pii_phrase(DEFAULTS["input_pii_policy"].block_types)
_PII_MASK_TEXT = pii_phrase(DEFAULTS["input_pii_policy"].mask_types)
# 올리기 요청 본문(약속서 03E 2절). 본문을 직접 읽어(request.form) FastAPI 가 모르므로 Swagger 에 손으로 적음
UPLOAD_BODY = {"requestBody": {"required": True, "content": {"multipart/form-data": {"schema": {
    "type": "object", "required": ["file", "mode"],
    "description": "머리말 없는 파일의 개정에서 칸을 보내지 않으면 앞 판의 값을 잇고, 빈 글자로 보내면 비웁니다. "
                   "`effective_from` · `effective_to` 는 잇지 않고, `security_level` 은 문서의 등급을 따릅니다. "
                   "머리말 있는 파일의 개정에서 `security_level` · `allowed_depts` 를 적지 않으면 문서의 지금 값을 따릅니다.",
    "properties": {
        "file": {"type": "string", "format": "binary", "description": f"원본 파일. 기본은 {shown(FORMATS)}, 회사 설정에 따라 다름. "
                                                                      "Markdown 은 UTF-8, 나머지는 머리말 값을 아래 칸으로 보냄"},
        "mode": {"type": "string", "enum": ["new", "new_version"]},
        "doc_id": {"type": "string", "description": "mode=new_version 이면 필수(고른 문서). 머리말 없는 새 문서에서 비우면 서버가 매김"},
        "reason": {"type": "string", "description": f"올리는 까닭. 앞 200자만 업로드 기록에. {_PII_BLOCK_TEXT} "
                                                   f"모양이면 400, {_PII_MASK_TEXT} 모양은 가리고 경고"},
        "via": {"type": "string", "enum": ["upload", "builder"], "default": "upload", "description": "사규 빌더의 발행이면 builder. 아래 세 칸은 그때만(아니면 422)"},
        "figures_confirmed": {"type": "string", "enum": ["true"], "description": "핵심 수치를 확인했음. via=builder 면 필수"},
        "source_doc_ids": {"type": "array", "items": _TEXT, "description": "근거로 고른 문서 ID 모두. via=builder 면 필수이고, 법령만 썼으면 빈 글자. "
                                                                          "여러 번 또는 쉼표로 이음. 개수는 설정 `builder_limits.sources_max_items` 까지"},
        "replaces_doc_id": {"type": "string", "description": "이 사규가 대신할 표준 양식 하나. 게시할 때 그 양식에 연결을 남김"},
        "effective_to": {"type": "string", "format": "date", "description": "효력 종료일. 머리말이 있는 파일에도 넣을 수 있음"},
        # 아래는 파일에 머리말이 없을 때만(있는데 보내면 422). 뜻 · 허용 값은 경계 계약 5.4
        "title": _TEXT, "doc_type": {"type": "string", "enum": list(ID_PREFIX)},
        "knowledge_pack": {"type": "string", "description": "새 문서에서 보내지 않으면 회사가 켠 업무 팩"}, "dept_owner": _TEXT,
        "allowed_depts": {"type": "array", "items": _TEXT, "description": "같은 이름으로 여러 번 또는 쉼표로 이음(FIN,HR)"},
        "source_tier": {"type": "integer", "enum": [1, 2]}, "security_level": {"type": "string", "enum": ["A", "B", "C", "D"]},
        "effective_from": {"type": "string", "format": "date"}, "chapter_id": _TEXT, "chapter_name": _TEXT,
        "source_org": {"type": "string", "description": f"참고한 원문의 기관 이름. {SOURCE_ORG_MAX}자까지"},
        "source_url": {"type": "string", "format": "uri", "description": "참고한 원문의 주소(http · https)"}}}}}}}

UPLOAD_RESPONSES = error_responses({
    400: (f"VALIDATION_FAILED: 머리말 글 값 · 업로드 사유에 {_PII_BLOCK_TEXT} 모양이 있음, 머리말 글 값에 특정 사람의 급여가 있음", IssuesError),
    401: None,
    403: "ROLE_REQUIRED: 워크플로우 정책상 허용되지 않은 역할·업로드 방식·문서 유형·보안 등급·소관 부서 · "
         + ACCOUNT_403,
    404: "NOT_FOUND: mode=new_version 인데 그 문서가 없거나 볼 수 없음, 열람 부서에 들지 않은 A급 문서의 새 판, 근거나 대신할 양식이 없거나 볼 수 없거나 게시돼 있지 않음",
    409: "CONFLICT: mode=new 인데 그 문서 ID가 이미 등록됐거나, 같은 문서 ID의 업로드가 처리 중이거나, 검수 대기 판이 이미 있거나, 대신할 양식을 이미 다른 사규가 대신함",
    413: "파일이 크기 상한을 넘음. 받는 도중에 끊으므로 본문 모양이 다를 수 있음",
    422: ("VALIDATION_FAILED: 입력·머리말 검사에 걸림(error.issues 에 오류 코드 목록)", IssuesError),
    429: None,
    500: None,
    503: "SERVICE_UNAVAILABLE: 원본 저장에 실패했거나, 일시 오류 재시도 후에도 PostgreSQL 접수 확정을 확인하지 못했습니다. "
         "마지막 커밋 응답이 유실된 경우 실제 접수가 기록되어 있을 수 있습니다. "
         "호출 한도를 확인하지 못한 경우에도 반환합니다.",
})

JOB_ERRORS = error_responses({  # 경로 인자(job_id 문자열)뿐이라 422 는 나올 수 없음(FastAPI 가 넣는 기본 422 는 main.create_app 에서 뺌)
    401: None,
    403: "ROLE_REQUIRED · " + ACCOUNT_403,
    404: "NOT_FOUND: 없는 job_id, 남의 job_id, 작업 결과 보관 기간(기본 90일, 회사 설정)이 지난 job_id",
    500: None, 503: None})

_HEADER = {"type": "string"}
ORIGINAL_RESPONSES = {
    200: {"description": "올린 파일 그대로. Markdown 은 저장한 글이라, 화면 입력으로 올렸으면 서버가 쓴 머리말이 앞에 있음",
          "content": {media_type: {"schema": {"type": "string", "format": "binary"}} for media_type in dict.fromkeys(f.media_type for f in FORMATS.values())},
          "headers": {"Content-Disposition": {"description": 'attachment; filename="<doc_id>_<doc_version>.<형식>"', "schema": _HEADER},
                      "Cache-Control": {"schema": _HEADER | {"const": "private, no-store"}},
                      "X-Content-Type-Options": {"schema": _HEADER | {"const": "nosniff"}}}},
    **error_responses({
        401: None,
        403: "ROLE_REQUIRED: 문서는 보이지만 올린 사람이 아니고 이 판을 검수할 규칙이 없음 · " + ACCOUNT_403,
        404: "NOT_FOUND: 없는 문서·판, 올린 사람도 검수자도 아님, 볼 수 없는 문서 · 판(관리자도), 퇴사자 폐기로 지웠거나 저장소에 없는 원본",
        409: "REVIEW_VERSION_CHANGED: 반려된 판이 아님",
        422: None, 429: None, 500: None, 503: "SERVICE_UNAVAILABLE: 원본 저장소나 DB 에서 읽지 못함"})}

# OpenAPI 3.1 확장에 표시할 SSE 한 건의 모양. data 는 조회(4.1)와 같은 본문의 JSON
SSE_ITEM = {"type": "object", "required": ["event", "data"], "properties": {
    "event": {"const": "status"},
    "data": {"type": "string", "contentMediaType": "application/json", "contentSchema": {"$ref": "#/components/schemas/JobView"}}}}

EVENTS_RESPONSES = {
    200: {"description": "상태가 바뀔 때마다 `event: status` 와 접수 경고를 포함한 진행 상태 본문(`data:`). 끝 상태를 보낸 뒤 닫음",
          "content": {"text/event-stream": {"schema": _TEXT, "x-sse-event-schema": SSE_ITEM}},
          "headers": {"Cache-Control": {"schema": {"type": "string", "const": "no-cache"}},
                      "X-Accel-Buffering": {"schema": {"type": "string", "const": "no"}}}},
    # 오류는 스트림을 열기 전에 JSON 으로 나감(의존성 _own_job). 모델을 주면 이 라우트의 text/event-stream 으로 적혀 직접 씀
    **{k: {**{f: v[f] for f in ("description", "headers") if f in v},
           "content": {"application/json": {"schema": {"$ref": "#/components/schemas/ErrorBody"}}}} for k, v in JOB_ERRORS.items()}}
