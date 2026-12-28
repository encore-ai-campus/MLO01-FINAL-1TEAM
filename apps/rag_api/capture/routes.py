"""캡처로 묻기 REST 라우터(`/api/v1/capture/text`, 1.0 밖)."""
from fastapi import APIRouter, Request

from rag_api.adapters.rest.deps import Active, pii_block
from rag_api.capture.image import JPEG, MEDIA_TYPES, PNG
from rag_api.capture.service import CaptureSettings, read_capture
from rag_api.contracts.capture import CaptureText
from rag_api.contracts.common import trace_id
from rag_shared import rate_limits
from rag_shared.errors import ACCOUNT_403, ApiError, error_responses
from rag_shared.policy_settings import request_policy

router = APIRouter()
PATH = "/capture/text"
_IMAGE = {"schema": {"type": "string", "format": "binary"}}


def capture_open(request: Request) -> bool:
    """회사가 켰고 글자 읽기 서버도 있는지. 경로와 화면의 단추(`ui/context`)가 같이 봄."""
    return request.app.state.text_reader is not None and request_policy(request, "capture").enabled


@router.post(PATH, summary="캡처에서 글자 뽑기",
             openapi_extra={"requestBody": {"required": True, "content": {PNG: _IMAGE, JPEG: _IMAGE}}},
             responses=error_responses({
                 401: None, 403: ACCOUNT_403, 404: "NOT_FOUND: 캡처로 묻기를 쓰지 않음(회사가 껐거나 글자 읽기 서버가 없음)",
                 413: "그림이 회사 설정 `capture.max_bytes`(기본 5MB)보다 큼. 받는 도중에 끊으므로 본문 모양이 다를 수 있음",
                 422: "VALIDATION_FAILED: Content-Type 이 image/png · image/jpeg 가 아니거나, 본문이 그 그림이 아니거나, 가로 × 세로가 너무 큼",
                 429: "RATE_LIMITED: AI 답변(`qa`)의 호출 한도를 넘음. 캡처 한 번도 답변 한 번으로 셈", 500: None,
                 503: "SERVICE_UNAVAILABLE: 글자 읽기 서버가 꺼졌거나 늦거나 바쁨, 그림을 제때 받지 못함, 또는 호출 한도나 DB 를 확인하지 못함"}))
async def capture_text(request: Request, ctx: Active) -> CaptureText:
    """승인된 계정만. 그림을 폼이 아니라 본문에 그대로 보냄. 그림과 뽑은 글은 어디에도 저장하지 않음.
    뽑은 글로 묻는 것은 사용자가 확인한 뒤 문서 검색이나 AI 답변 API 로 따로."""
    # 본문은 `read_capture` 안에서 처음 읽음: 인자로 받으면 계정을 보기 전에 다 올라옴
    if not capture_open(request):
        raise ApiError(404, "NOT_FOUND", "캡처로 묻기를 쓰지 않습니다.")
    media_type = request.headers.get("content-type", "").partition(";")[0].strip().lower()
    if media_type not in MEDIA_TYPES:
        raise ApiError(422, "VALIDATION_FAILED", f"Content-Type 은 {' · '.join(MEDIA_TYPES)} 만 됩니다.")
    tid = trace_id(request)
    await rate_limits.enforce(request, ctx, "qa", tid)
    settings = CaptureSettings(pii_block(request), request_policy(request, "capture").code_prefixes)
    return await read_capture(request, request.app.state.text_reader, media_type, settings, tid)
