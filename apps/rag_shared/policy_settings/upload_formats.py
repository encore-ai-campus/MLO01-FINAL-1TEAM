"""`system_setting('upload_formats')` — 어떤 형식을 받고, 변환을 어디까지 할지. 검수할지는 형식이 아니라 올린 사람을 봄(`upload_review_permissions`).

받는 형식은 접수할 때의 값, 쪽수와 시간은 워커가 작업을 처리할 때의 값을 씁니다.
`copy_ban_words` 는 머리글 · 바닥글에 찍혀 있으면 그 문서를 읽지 않는 말이다. 비우면 PDF 의 복사 제한 설정만 본다. 이 칸은 저장값에 없으면 기본값이고,
기본값이면 저장값에 적지 않는다(그 칸을 모르는 옛 앱이 멈추지 않게). 나머지 칸은 필수(기본을 채우지 않음). DB CHECK(증분 20261231_13)와 판정이 같고 통합 시험이 견준다.
"""
from typing import Annotated

from pydantic import Field, StrictInt, model_serializer, model_validator

from rag_shared.upload_formats import FORMATS, MARKDOWN, FormatName
from rag_shared.policy.who import PolicyModel, check_unique
from rag_shared.policy_settings.auto_classify import Words

COPY_BAN_WORDS = ("복사 금지", "복제 금지")


class UploadFormatsPolicy(PolicyModel):
    allowed: tuple[FormatName, ...]  # `md` 는 뺄 수 없음
    max_pages: Annotated[StrictInt, Field(ge=1, le=600)]  # PDF 쪽수
    timeout_seconds: Annotated[StrictInt, Field(ge=5, le=300)]  # 문서 하나를 바꾸는 시간. 한 번에 하나만 바꿔 뒤의 문서가 이만큼 기다릴 수 있음
    copy_ban_words: Words = COPY_BAN_WORDS  # 빈칸은 무시하고 견줌

    @model_serializer(mode="wrap")
    def _written_only(self, dump):
        written = dump(self)
        if self.copy_ban_words == COPY_BAN_WORDS:
            written.pop("copy_ban_words", None)
        return written

    @model_validator(mode="after")
    def check_lists(self):
        check_unique(self.allowed, "allowed")
        if MARKDOWN not in self.allowed:
            raise ValueError(f"allowed must contain {MARKDOWN}")
        return self


DEFAULT_UPLOAD_FORMATS = UploadFormatsPolicy(allowed=tuple(FORMATS), max_pages=300, timeout_seconds=60)
