"""캡처로 묻기 응답 계약(docs/api/capture_text.md)."""
from pydantic import BaseModel, ConfigDict, Field


class ErrorCode(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)
    code: str
    line: int = Field(description="`lines` 의 몇째 줄인지. 0 부터")


class CaptureText(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)
    lines: list[str] = Field(description="그림에서 읽은 줄. 회사가 막는 종류의 번호는 `[주민번호]` 처럼 가림. 글자가 없으면 빈 배열")
    error_codes: list[ErrorCode] = Field(description="회사가 정한 앞글자로 시작하는 오류 코드. 없으면 빈 배열")
    trace_id: str
