"""WEB adapter for the provisional capture question contract (MLO01FINAL-191)."""
from typing import Literal

from fastapi import Request
from pydantic import BaseModel, Field, StrictBool, ValidationError
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from ui.api_client import ApiFailure, call, invalid_response
from ui.doc_ids import require_doc_id, valid_doc_id

IMAGE_LIMIT = 960 * 1024
SIGNATURES = {"image/png": b"\x89PNG\r\n\x1a\n", "image/jpeg": b"\xff\xd8\xff"}
MESSAGES = {
    "recognition_failed": "이미지의 글자를 인식하지 못했습니다. 글자가 선명한 캡처를 다시 선택해 주세요.",
    "insufficient_evidence": "열람할 수 있는 사규에서 답변 근거를 찾지 못했습니다. 질문을 구체적으로 적거나 다른 캡처를 선택해 주세요.",
}


class Source(BaseModel):
    allowed: StrictBool
    doc_type: Literal["official_policy"]
    doc_id: str
    doc_version: str = Field(min_length=1, max_length=32)
    chunk_id: str = Field(min_length=1, max_length=128)
    title: str = Field(min_length=1)
    clause_label: str = Field(min_length=1)


class Sentence(BaseModel):
    text: str = Field(min_length=1)
    citations: list[str] = Field(min_length=1)


class CaptureAnswer(BaseModel):
    result: Literal["answered"]
    answer: list[Sentence] = Field(min_length=1)
    evidence: list[Source] = Field(min_length=1)


def answer_context(payload, scope):
    kind = payload.get("result")
    if isinstance(kind, str) and kind in MESSAGES:
        return {"notice": MESSAGES[kind]}
    try:
        answer = CaptureAnswer.model_validate(payload, strict=True)
    except ValidationError:
        raise invalid_response() from None
    sources = {s.chunk_id: s for s in answer.evidence}
    cited = {key for line in answer.answer for key in line.citations}
    if (len(sources) != len(answer.evidence) or cited != sources.keys()
            or any(not s.allowed or not valid_doc_id(s.doc_id) or (scope and s.doc_id != scope)
                   for s in sources.values())):
        raise invalid_response()
    return {"sentences": answer.answer, "sources": sources}


async def capture_question(request: Request):
    # Bound the entire stream below Starlette's file rollover threshold, even without Content-Length.
    async def bounded():
        size = 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > 1024 * 1024:
                raise MultiPartException("Request too large")
            yield chunk

    invalid = ApiFailure(422, "INVALID_CAPTURE", "960KB 이하의 PNG 또는 JPG 이미지 한 장을 다시 선택해 주세요.")
    try:
        fields = await MultiPartParser(request.headers, bounded(), max_files=1, max_fields=2,
                                       max_part_size=4096).parse()
    except (MultiPartException, ValueError):
        raise invalid from None
    try:
        image = fields.get("image")
        question = fields.get("question")
        scope = fields.get("doc_ids", "")
        if (not isinstance(image, UploadFile) or image.content_type not in SIGNATURES
                or not image.size or image.size > IMAGE_LIMIT):
            raise invalid
        if not isinstance(question, str) or not 1 <= len(question.strip()) <= 500:
            raise ApiFailure(422, "INVALID_QUESTION", "질문을 500자 이내로 입력해 주세요.")
        data = {"question": question.strip()}
        if scope:
            require_doc_id(scope)
            data["doc_ids"] = scope
        raw = await image.read()
        if not raw.startswith(SIGNATURES[image.content_type]):
            raise invalid
        mime = image.content_type
    finally:
        await fields.close()

    try:
        payload = await call(request, "POST", "/api/v1/qa/capture", origin=request.app.state.public_origin,
                             data=data, files={"image": ("capture", raw, mime)})
    except ApiFailure as exc:
        if exc.http_status == 401:
            raise
        if exc.http_status == 403:
            raise ApiFailure(403, "FORBIDDEN", "캡처로 질문할 권한이 없습니다.") from None
        raise ApiFailure(exc.http_status, "CAPTURE_FAILED", "캡처를 처리하지 못했습니다. 이미지를 다시 선택해 주세요.") from None
    return answer_context(payload, scope)
