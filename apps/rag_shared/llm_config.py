"""LLM 을 부르는 데 드는 환경 변수. APP 의 `Config` 가 이어받고, 정해진 시각 작업은 이것만 읽음. 변수 이름은 필드 이름의 대문자(예: `LLM_BASE_URL`)."""
import math
import os
from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from functools import cached_property
from types import MappingProxyType
from typing import Any, Self, get_type_hints
from urllib.parse import urlsplit

from rag_shared.llm_options import OFFICIAL_URLS, is_loopback, origin, request_options
from rag_shared.llm_policy import TransferPolicy, load_transfer_policy

DEFAULT_LLM_MAX_TOKENS = 4096
DEFAULT_LLM_THINKING = ""
VALID_LLM_THINKING = frozenset({"", "disabled", "adaptive"})


@dataclass(frozen=True, kw_only=True)
class LLMConfig:
    # 답변 LLM(OpenAI 호환, qa 계획 3.5·3.7). 주소가 비면 LLM 없이 대체 응답(시험이 실수로 실제 서버에 닿지 않게)
    llm_provider: str = "compatible"
    llm_options_profile: str = "standard"
    llm_transfer_policy_file: str = field(default="", repr=False)
    llm_base_url: str = ""
    llm_model: str = ""  # 주소가 있으면 필수
    llm_api_key: str = field(default="unused", repr=False)
    llm_timeout_s: float = 20.0  # QA 기준서(2026-12-01) 4절 권장 기본값. 넘으면 대체 응답. 운영 값은 분석 과제 2
    llm_max_tokens: int = DEFAULT_LLM_MAX_TOKENS  # 기본 출력 상한(구조화 JSON 잘림 방지)
    llm_temperature: float = 0.0
    llm_top_p: float = 0.9  # 기준서 4절
    llm_reasoning_effort: str = "none"  # 생각 모드 끄기. 빈 값이면 보내지 않음
    llm_thinking: str = DEFAULT_LLM_THINKING  # Anthropic thinking 모드("" | "disabled" | "adaptive")
    llm_max_concurrency: int = 1  # 프로세스당 동시 LLM 호출 수. LLM 서버가 실제로 동시에 처리하는 수에 맞춤
    llm_slot_wait_s: float = 2.0  # 자리가 안 나면 LLM_SATURATED 대체 응답. 백엔드 임시값(15-03)

    def __post_init__(self):
        self._check_provider()
        if self.llm_url:
            self._check_destination()
            _ = self.llm_request_options
        if not 0 < self.llm_timeout_s < math.inf:  # nan 이면 시간 상한이 걸리지 않음
            raise ValueError(f"LLM_TIMEOUT_S: 0 보다 큰 유한한 값이어야 합니다 ({self.llm_timeout_s})")
        if not 0 < self.llm_top_p <= 1:  # 0 이면 고를 낱말이 없음. nan 은 비교가 거짓이라 여기서 걸림
            raise ValueError(f"LLM_TOP_P: 0 보다 크고 1 이하여야 합니다 ({self.llm_top_p})")
        for name in ("llm_slot_wait_s", "llm_temperature"):  # 슬롯 대기 0 = 기다리지 않음. temperature nan 이면 요청마다 실패
            if not 0 <= getattr(self, name) < math.inf:
                raise ValueError(f"{name.upper()}: 0 이상 유한한 값이어야 합니다 ({getattr(self, name)})")
        check_counts(self, ("llm_max_tokens", "llm_max_concurrency"))  # 동시 0 이면 모든 답변이 슬롯 초과

    def _check_provider(self) -> None:
        if self.llm_provider not in ("compatible", *OFFICIAL_URLS):
            raise ValueError("LLM_PROVIDER must be compatible, openai or anthropic")
        if self.llm_thinking not in VALID_LLM_THINKING:
            raise ValueError("LLM_THINKING must be empty, disabled or adaptive")
        if self.llm_url and self.llm_provider != "anthropic" and self.llm_thinking:
            raise ValueError("LLM_THINKING is only supported for anthropic")

    def _check_destination(self) -> None:
        destination = origin(self.llm_url)
        if not self.llm_model.strip():
            raise ValueError("LLM_MODEL is required for generation")
        if self.llm_provider not in OFFICIAL_URLS:
            return
        official = OFFICIAL_URLS[self.llm_provider]
        if destination != origin(official) or urlsplit(self.llm_url).path.rstrip("/") != urlsplit(official).path:
            raise ValueError("LLM_BASE_URL must match the official provider endpoint")
        if not self.llm_api_key or self.llm_api_key == "unused" or any(not 33 <= ord(c) <= 126 for c in self.llm_api_key):
            raise ValueError("LLM_API_KEY is required for the official provider")

    @cached_property
    def llm_request_options(self) -> Mapping[str, object]:
        return MappingProxyType(request_options(self))

    @cached_property
    def llm_transfer_policy(self) -> TransferPolicy:
        return load_transfer_policy(self.llm_transfer_policy_file)

    @property
    def llm_url(self) -> str:
        return self.llm_base_url or OFFICIAL_URLS.get(self.llm_provider, "")

    @property
    def llm_is_local(self) -> bool:
        return bool(self.llm_url and self.llm_provider == "compatible" and is_loopback(origin(self.llm_url)))

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> Self:
        return cls(**env_values(cls, env))


def check_counts(config, names: tuple[str, ...]) -> None:
    for name in names:
        val = getattr(config, name)
        if isinstance(val, bool) or val < 1:
            raise ValueError(f"{name.upper()}: 1 이상이어야 합니다 ({val})")


def env_values(cls, env: Mapping[str, str]) -> dict[str, Any]:
    """설정 클래스의 필드 가운데 환경 변수가 있는 것."""
    types = get_type_hints(cls)  # f.type 는 문자열일 수도 있어 실제 형으로 받음
    return {f.name: _parse(f.name.upper(), raw, types[f.name]) for f in fields(cls) if (raw := env.get(f.name.upper())) is not None}


def _parse(name: str, raw: str, typ: type):
    if typ is bool:
        if raw.lower() not in ("true", "false"):
            raise ValueError(f"{name}: true 또는 false 여야 합니다 ({raw!r})")
        return raw.lower() == "true"
    return typ(raw)
