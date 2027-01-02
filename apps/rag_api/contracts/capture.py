"""캡처로 묻기 응답 계약(docs/api/capture_text.md)."""
from pydantic import BaseModel, Field


class ErrorCode(BaseModel):
    code: str
    line: int = Field(description="`lines` 의 몇째 줄인지. 0 부터")


class CaptureText(BaseModel):
    lines: list[str] = Field(description="그림에서 읽은 줄. 기본은 읽은 그대로이고, 회사가 질문의 개인정보를 가리기로 했으면(회사 설정 `input_pii_policy.questions` 가 `mask`) 번호 · 연락처 · 급여를 글자마다 `●` 로 가림(`●●●●●●-●●●●●●●`. 빈칸 · `|` · `-` 는 남음). 글자가 없으면 빈 배열")
    error_codes: list[ErrorCode] = Field(description="회사가 정한 앞글자로 시작하는 오류 코드. 없으면 빈 배열")
    trace_id: str
