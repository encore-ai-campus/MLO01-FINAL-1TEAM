"""모델 서버의 엔진(임베딩 · LLM · 글자 읽기를 돌리는 서비스)이 떠 있는지 상태 주소로 물음. 모델을 돌려 보지 않고 API 열쇠도 보내지 않음."""
from collections.abc import Sequence

import httpx

from rag_shared.server_state import LIMIT_S, Probe, Unanswered

# 쓰임의 이름. 로그와 지표에는 주소가 아니라 이것만 남음
EMBEDDING, LLM, TEXT_READING = "embedding", "llm", "text_reading"


class Engines:
    """상태 주소마다 하나. 여러 쓰임이 한 엔진에 기대도 한 번만 물음."""

    def __init__(self, ca_file: str = "") -> None:
        """`ca_file` 은 회사 인증서: 공인 인증서에 더해 받아들임."""
        self._ca_file = ca_file
        self._probes: dict[tuple[str, str], Probe] = {}

    def probes(self, urls: Sequence[str], *, ca_file: str | None = None) -> list[Probe]:
        trust = self._ca_file if ca_file is None else ca_file
        for url in urls:
            key = (url, trust)
            if key not in self._probes:
                self._probes[key] = self._probe(url, ca_file=trust) if trust else self._probe(url)
        return [self._probes[(url, trust)] for url in urls]

    def _probe(self, url: str, *, ca_file: str = "") -> Probe:
        trusted = httpx.create_ssl_context()
        if ca_file:
            trusted.load_verify_locations(cafile=ca_file)
        client = httpx.AsyncClient(verify=trusted, timeout=LIMIT_S, follow_redirects=False, trust_env=False)

        async def ask() -> None:
            refuse_5xx(await client.get(url))
        return Probe(ask, client.aclose)


def refuse_5xx(response: httpx.Response) -> None:
    """4xx 는 답한 것: 열쇠를 건 서버는 열쇠 없는 물음에 401 을 냄."""
    if response.status_code >= 500:
        raise Unanswered(f"HTTP_{response.status_code}")
