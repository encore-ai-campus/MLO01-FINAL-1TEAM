"""Isolate generation transport measurements and keep provider wire details out of logs."""
import logging
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from time import monotonic

import httpx


@dataclass
class Transmission:
    started: float | None = None
    headers_sent: bool = False
    latency_s: float | None = None
    status_code: int | None = None

    @property
    def left(self) -> bool:
        """요청이 밖으로 나갔는지(머리를 다 보냈거나 답이 왔음)."""
        return self.headers_sent or self.status_code is not None

    async def trace(self, event, _info):
        if event in ("http11.send_request_headers.started", "http2.send_request_headers.started"):
            self.started = monotonic()
        elif event in ("http11.send_request_headers.complete", "http2.send_request_headers.complete"):
            self.headers_sent = True


_current: ContextVar[Transmission | None] = ContextVar("llm_transmission", default=None)


@contextmanager
def observe_transmission(attempt: Transmission):
    token = _current.set(attempt)
    try:
        yield
    finally:
        _current.reset(token)


def _outside_generation(_record):
    return _current.get() is None


for _name in ("httpx", "httpcore.connection", "httpcore.http11", "httpcore.http2",
              "openai", "openai._base_client", "openai._response", "openai._legacy_response",
              "anthropic", "anthropic._base_client", "anthropic._response", "anthropic._legacy_response"):
    logging.getLogger(_name).addFilter(_outside_generation)


class MeasuredTransport(httpx.AsyncBaseTransport):
    def __init__(self, transport=None):
        self._transport = transport if transport is not None else httpx.AsyncHTTPTransport(trust_env=False)

    async def handle_async_request(self, request):
        attempt = _current.get()
        if attempt is None:
            raise RuntimeError("LLM transport requires a generation call")
        transport_started = monotonic()
        request.extensions["trace"] = attempt.trace
        try:
            response = await self._transport.handle_async_request(request)
            attempt.status_code = response.status_code
            await response.aread()
            return response
        finally:
            if attempt.headers_sent or attempt.status_code is not None:
                started = attempt.started if attempt.started is not None else transport_started
                attempt.latency_s = monotonic() - started

    async def aclose(self):
        await self._transport.aclose()
