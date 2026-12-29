"""글자 읽기 서버의 환경 변수: 서버의 성능과 자리에 걸린 값이라 회사 설정이 아님. 이름은 필드 이름의 대문자(예: `TEXT_READING_ORIGIN`)."""
import math
import os
import ssl
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Self

from rag_shared.env_config import check_counts, env_values, health_urls, is_loopback, origin
from rag_shared.internal_http import https_origin
from rag_shared.text_reading.wire import APIS

ORIGIN = "TEXT_READING_ORIGIN"


@dataclass(frozen=True)
class TextReadingSettings:
    text_reading_origin: str = ""  # `https://host[:port]`. 비면 기능이 꺼짐. `http` 는 같은 컴퓨터만
    # 글자를 읽는 엔진의 상태 주소(쉼표로 여럿). 비우면 `<text_reading_origin>/health`. PaddleX 의 `/health` 는 뒤에 따로 띄운 모델 서버를 보지 않으므로,
    # PaddleOCR-VL 처럼 뒤에 vLLM 이 있으면 그 `/health` 도 함께 적음
    text_reading_health_urls: str = ""
    text_reading_api: str = "ocr"  # 서버에 띄운 모델의 답: `ocr`(PP-OCRv5) · `layout`(PaddleOCR-VL). 앱과 워커가 따로 고름
    text_reading_ca_file: str = ""  # 회사 인증서. 이것으로 확인되는 서버에만 그림을 보냄
    text_reading_timeout_s: float = 10.0  # 자리 기다리기 · 그림 받기 · 읽기 각각의 끝
    text_reading_max_concurrency: int = 2  # 프로세스당 함께 읽는 수. 메모리에 함께 올라가는 그림의 수이기도 함

    def __post_init__(self) -> None:
        if self.text_reading_api not in APIS:
            raise ValueError(f"TEXT_READING_API: {' · '.join(APIS)} 가운데 하나여야 합니다 ({self.text_reading_api!r})")
        if not 0 < self.text_reading_timeout_s < math.inf:
            raise ValueError(f"TEXT_READING_TIMEOUT_S: 0 보다 큰 유한한 값이어야 합니다 ({self.text_reading_timeout_s})")
        check_counts(self, ("text_reading_max_concurrency",))
        if self.text_reading_origin:
            _ = self.health
        if not self.text_reading_origin or self.is_local_http:
            return
        https_origin(self.text_reading_origin, ORIGIN)
        if not self.text_reading_ca_file:
            raise ValueError("TEXT_READING_CA_FILE is required for an HTTPS TEXT_READING_ORIGIN")
        try:
            ssl.create_default_context(cafile=self.text_reading_ca_file)
        except OSError as exc:  # 없는 파일, 인증서가 아닌 파일
            raise ValueError(f"TEXT_READING_CA_FILE: 인증서 파일을 읽지 못합니다 ({type(exc).__name__})") from None

    @property
    def health(self) -> tuple[str, ...]:
        return health_urls(self.text_reading_health_urls, f"{self.text_reading_origin.rstrip('/')}/health", env_name="TEXT_READING_HEALTH_URLS")

    @property
    def is_local_http(self) -> bool:
        """같은 컴퓨터의 `http://host[:port]`."""
        server = origin(self.text_reading_origin, env_name=ORIGIN)
        if server[0] != "http" or self.text_reading_origin.removesuffix("/").count("/") != 2:  # 경로가 붙음
            return False
        return is_loopback(server)

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> Self:
        return cls(**env_values(cls, env))
