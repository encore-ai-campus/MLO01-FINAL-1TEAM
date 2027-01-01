"""`system_setting('scan')` — 스캔본 PDF 의 글자를 그림에서 읽을지와 그 끝. 워커가 작업마다 읽음.

그림에서 읽은 문서를 늘 사람이 본 뒤에 게시하는 것 · 그림을 저장하지 않는 것 · 회사 밖으로 보내지 않는 것은 여기서 바꾸지 못하는 고정 규칙.
모든 칸이 필수(기본을 채우지 않음). DB CHECK(증분 20261231_09)와 판정이 같고 통합 시험이 견준다.
"""
from typing import Annotated

from pydantic import Field, StrictBool, StrictInt

from rag_shared.policy.who import PolicyModel


class ScanPolicy(PolicyModel):
    enabled: StrictBool  # 켜도 글자 읽기 서버의 주소가 없으면 꺼짐
    max_pages: Annotated[StrictInt, Field(ge=1, le=600)]  # 문서 하나에서 그림으로 읽는 쪽수
    timeout_seconds: Annotated[StrictInt, Field(ge=10, le=3600)]  # 문서 하나의 그림을 읽는 시간의 합. 그동안 뒤의 Word · 한글 · PDF 가 기다림


DEFAULT_SCAN = ScanPolicy(enabled=True, max_pages=100, timeout_seconds=600)
