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
    latency_s: float | None = None
    status_code: int | None = None

    async def trace(self, event, _info):
        if event in ("http11.send_request_headers.started", "http2.send_request_headers.started"):
            self.started = monotonic()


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
        self._mock = transport is not None
        self._transport = transport if self._mock else httpx.AsyncHTTPTransport(trust_env=False)

    async def handle_async_request(self, request):
        attempt = _current.get()
        if attempt is None:
            raise RuntimeError("LLM transport requires a generation call")
        if self._mock:
            attempt.started = monotonic()
        else:
            request.extensions["trace"] = attempt.trace
        try:
            response = await self._transport.handle_async_request(request)
            attempt.status_code = response.status_code
            await response.aread()
            return response
        finally:
            if attempt.started is not None:
                attempt.latency_s = monotonic() - attempt.started

    async def aclose(self):
        await self._transport.aclose()
