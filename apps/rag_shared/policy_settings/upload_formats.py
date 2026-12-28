"""`system_setting('upload_formats')` — 어떤 형식을 받고, 변환을 어디까지 할지. 누가 어떤 형식을 검수 없이 올리는지는 `upload_review_permissions` 의 `formats`.

받는 형식은 접수할 때의 값, 쪽수와 시간은 워커가 작업을 처리할 때의 값을 씁니다.
모든 칸이 필수(기본을 채우지 않음). DB CHECK(증분 20261227_02)와 판정이 같고 통합 시험이 견준다.
"""
from typing import Annotated

from pydantic import Field, StrictInt, model_validator

from rag_shared.upload_formats import FORMATS, MARKDOWN, FormatName
from rag_shared.policy.permission import PolicyModel, check_unique


class UploadFormatsPolicy(PolicyModel):
    allowed: tuple[FormatName, ...]  # `md` 는 뺄 수 없음
    max_pages: Annotated[StrictInt, Field(ge=1, le=600)]  # PDF 쪽수
    timeout_seconds: Annotated[StrictInt, Field(ge=5, le=300)]  # 문서 하나를 바꾸는 시간. 한 번에 하나만 바꿔 뒤의 문서가 이만큼 기다릴 수 있음

    @model_validator(mode="after")
    def check_lists(self):
        check_unique(self.allowed, "allowed")
        if MARKDOWN not in self.allowed:
            raise ValueError(f"allowed must contain {MARKDOWN}")
        return self


DEFAULT_UPLOAD_FORMATS = UploadFormatsPolicy(allowed=tuple(FORMATS), max_pages=300, timeout_seconds=60)
