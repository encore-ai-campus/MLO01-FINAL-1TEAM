"""`system_setting('capture')` — 캡처로 묻기. 다음 요청부터 반영됨.

그림을 저장하지 않는 것 · 회사 밖으로 보내지 않는 것 · 승인된 계정만 쓰는 것은 여기서 바꾸지 못하는 고정 규칙.
모든 칸이 필수(기본을 채우지 않음). DB CHECK(증분 20261231_08)와 판정이 같고 통합 시험이 견준다.
"""
from typing import Annotated

from pydantic import Field, StrictBool, StrictInt, StringConstraints, field_validator

from rag_shared.policy.who import PolicyModel, check_unique

IMAGE_MAX = 10_485_760  # 그림을 메모리에 다 올려 끝을 둠(앞단 프록시와 맞춤)
# 정규식이 아니라 앞글자: 잘못 쓴 정규식 하나가 앱 전체를 멈출 수 있고 DB 로는 못 막음
Prefix = Annotated[str, StringConstraints(pattern=r"^[A-Za-z][A-Za-z0-9_-]{0,19}$")]


class CapturePolicy(PolicyModel):
    enabled: StrictBool  # 켜도 글자 읽기 서버의 주소가 없으면 꺼짐
    max_bytes: Annotated[StrictInt, Field(ge=1, le=IMAGE_MAX)]  # 그림의 크기
    code_prefixes: Annotated[tuple[Prefix, ...], Field(max_length=20)]  # 오류 코드의 앞글자. 비우면 코드를 찾지 않음

    @field_validator("code_prefixes")
    @classmethod
    def check_prefixes(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        check_unique(values, "code_prefixes")
        return values


DEFAULT_CAPTURE = CapturePolicy(enabled=True, max_bytes=5_242_880, code_prefixes=("ERR-",))
