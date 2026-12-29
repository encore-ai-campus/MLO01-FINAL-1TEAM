"""글자 읽기 서버를 HTTP 로 부름. 회사 인증서를 가진 서버(또는 같은 컴퓨터)만, 리다이렉트와 프록시 환경 변수는 따르지 않음."""
import asyncio
import logging
import ssl
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx

from rag_shared import metrics
from rag_shared.internal_http import internal_https_client
from rag_shared.server_state import ServerState
from rag_shared.text_reading import BAD_ANSWER, BUSY, CERTIFICATE, DOWN, REFUSED, SERVER_ERROR, TIMEOUT, UNREACHABLE, Block, ReadFailed, TextReader, wire
from rag_shared.text_reading.settings import ORIGIN, TextReadingSettings

log = logging.getLogger(__name__)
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
        self.server: ServerState | None = None  # 글자를 읽는 엔진의 상태. 앱과 워커가 넣음. 없으면(명령) 늘 부름
        self._api = wire.APIS[cfg.text_reading_api]
        self._http = _http(cfg)
        self._slots = asyncio.Semaphore(cfg.text_reading_max_concurrency)

    @asynccontextmanager
    async def slot(self) -> AsyncIterator[None]:
        if self.server is not None and not self.server.alive:  # 그림을 받기 전에
            raise ReadFailed(DOWN)
        try:
            async with asyncio.timeout(self.timeout_s):
                await self._slots.acquire()
        except TimeoutError:
            raise ReadFailed(BUSY) from None
        try:
            yield
        finally:
            self._slots.release()

    async def read(self, image: bytes) -> list[Block]:
        try:
            with metrics.text_reading():
                return await self._read(image)
        except ReadFailed as e:
            if self.server is not None and e.code in (TIMEOUT, UNREACHABLE, SERVER_ERROR):
                self.server.suspect()
            raise

    async def _read(self, image: bytes) -> list[Block]:
        try:
            async with asyncio.timeout(self.timeout_s):
                return wire.blocks(self._api, await self._ask(image))
        except ReadFailed:
            raise
        except (TimeoutError, httpx.TimeoutException):
            raise ReadFailed(TIMEOUT) from None
        except httpx.TransportError as exc:
            raise ReadFailed(CERTIFICATE if _is_certificate(exc) else UNREACHABLE) from None
        except Exception:  # 답을 읽다 난 예외에는 뽑은 글이 들어 있을 수 있음
            raise ReadFailed(BAD_ANSWER) from None

    async def _ask(self, image: bytes) -> bytes:
        async with self._http.stream("POST", **wire.request(self._api, image)) as response:
            if response.status_code != 200:
                log.warning("글자 읽기 서버가 거절함: HTTP %d", response.status_code, extra={"event": "text_reading.refused", "code": f"HTTP_{response.status_code}"})
                raise ReadFailed(SERVER_ERROR if response.status_code >= 500 else REFUSED)
            return await _body(response)

    async def close(self) -> None:
        await self._http.aclose()


@asynccontextmanager
async def scan_reader(server: ServerState | None = None) -> AsyncIterator[TextReader | None]:
    """PIPE 의 프로세스 하나(워커 · 이관 · 퇴사자 폐기)가 스캔본에 쓸 것. 환경 변수로 만들고 끝나면 닫음."""
    reader = text_reader(TextReadingSettings.from_env())
    log.info("스캔본의 글자 읽기 서버: %s", "있음" if reader else "없음(스캔본은 읽지 않음)", extra={"event": "startup.text_reading"})
    if reader is not None:
        reader.server = server
    try:
        yield reader
    finally:
        if reader is not None:
            await reader.close()


def text_reader(cfg: TextReadingSettings) -> TextReader | None:
    """주소가 비면 None(기능이 꺼짐)."""
    return HttpTextReader(cfg) if cfg.text_reading_origin else None
