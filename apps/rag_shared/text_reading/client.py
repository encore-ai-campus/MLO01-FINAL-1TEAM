"""글자 읽기 서버를 HTTP 로 부름. 회사 인증서를 가진 서버(또는 같은 컴퓨터)만, 리다이렉트와 프록시 환경 변수는 따르지 않음."""
import asyncio
import ssl
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx

from rag_shared import metrics
from rag_shared.internal_http import internal_https_client
from rag_shared.text_reading import BAD_ANSWER, BUSY, CERTIFICATE, REFUSED, TIMEOUT, UNREACHABLE, ReadFailed, TextReader, wire
from rag_shared.text_reading.settings import ORIGIN, TextReadingSettings

ANSWER_MAX = 1_048_576  # 화면 한 장의 글은 수십 KB. 입력 그림을 돌려주는 답을 메모리에 다 올리지 않음


def _http(cfg: TextReadingSettings) -> httpx.AsyncClient:
    if cfg.is_local_http:
        return httpx.AsyncClient(base_url=cfg.text_reading_origin, timeout=cfg.text_reading_timeout_s, follow_redirects=False, trust_env=False)
    return internal_https_client(cfg.text_reading_origin, cfg.text_reading_ca_file, setting=ORIGIN, timeout=cfg.text_reading_timeout_s)


def _is_certificate(exc: BaseException | None) -> bool:
    """`httpx` 는 인증서 문제도 접속 실패로 싸므로 원인을 따라감."""
    while exc is not None and not isinstance(exc, ssl.SSLCertVerificationError):
        exc = exc.__cause__ or exc.__context__
    return exc is not None


async def _body(response: httpx.Response) -> bytes:
    answer = bytearray()
    async for part in response.aiter_bytes():
        answer += part
        if len(answer) > ANSWER_MAX:
            raise ReadFailed(BAD_ANSWER)
    return bytes(answer)


class HttpTextReader:
    def __init__(self, cfg: TextReadingSettings) -> None:
        self.timeout_s = cfg.text_reading_timeout_s
        self._http = _http(cfg)
        self._slots = asyncio.Semaphore(cfg.text_reading_max_concurrency)

    @asynccontextmanager
    async def slot(self) -> AsyncIterator[None]:
        try:
            async with asyncio.timeout(self.timeout_s):
                await self._slots.acquire()
        except TimeoutError:
            raise ReadFailed(BUSY) from None
        try:
            yield
        finally:
            self._slots.release()

    async def read(self, image: bytes, media_type: str) -> list[str]:
        with metrics.text_reading():
            return await self._read(image, media_type)

    async def _read(self, image: bytes, media_type: str) -> list[str]:
        try:
            async with asyncio.timeout(self.timeout_s):
                return wire.lines(await self._ask(image, media_type))
        except ReadFailed:
            raise
        except (TimeoutError, httpx.TimeoutException):
            raise ReadFailed(TIMEOUT) from None
        except httpx.TransportError as exc:
            raise ReadFailed(CERTIFICATE if _is_certificate(exc) else UNREACHABLE) from None
        except Exception:  # 답을 읽다 난 예외에는 뽑은 글이 들어 있을 수 있음
            raise ReadFailed(BAD_ANSWER) from None

    async def _ask(self, image: bytes, media_type: str) -> bytes:
        async with self._http.stream("POST", **wire.request(image, media_type)) as response:
            if response.status_code != 200:
                raise ReadFailed(REFUSED)
            return await _body(response)

    async def close(self) -> None:
        await self._http.aclose()


def text_reader(cfg: TextReadingSettings) -> TextReader | None:
    """주소가 비면 None(기능이 꺼짐)."""
    return HttpTextReader(cfg) if cfg.text_reading_origin else None
