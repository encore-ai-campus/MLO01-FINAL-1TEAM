"""Structured generation with a shared slot, timeout and outbound boundary."""
import asyncio
import logging
import os
from typing import TypeVar

import anthropic
import httpx
import openai
import pydantic
from openai import AsyncOpenAI

from rag_api.shared.config import Config
from rag_api.shared.llm_options import origin
from rag_api.shared.llm_policy import ApproveTransfer, BASE_FIELDS, GRADES, InputScope, Transfer
from rag_api.shared.llm_transport import MeasuredTransport, Transmission, observe_transmission

T = TypeVar("T", bound=pydantic.BaseModel)
log = logging.getLogger(__name__)


class LLMFailed(Exception):
    def __init__(self, code: str, detail: str):
        super().__init__(f"{code}: {detail}")
        self.code, self.detail = code, detail


def anthropic_messages(messages: list[dict]) -> tuple[str, list[dict]]:
    system = "\n\n".join(message["content"] for message in messages if message["role"] == "system")
    return system, [message for message in messages if message["role"] != "system"]


class LLMClient:
    def __init__(self, cfg: Config, *, approve: ApproveTransfer | None = None, transport=None):
        self.cfg, self._approve = cfg, approve
        self._origin = origin(cfg.llm_url)
        self._options = cfg.llm_request_options
        self._slot = asyncio.Semaphore(cfg.llm_max_concurrency)
        claude = cfg.llm_provider == "anthropic"
        if not claude and os.environ.get("OPENAI_CUSTOM_HEADERS"):
            raise ValueError("Use explicit LLM settings instead of OPENAI_CUSTOM_HEADERS")
        http = httpx.AsyncClient(
            timeout=cfg.llm_timeout_s, follow_redirects=False, trust_env=False,
            event_hooks={"request": [self._check_destination]}, transport=MeasuredTransport(transport),
        )
        kwargs = dict(base_url=cfg.llm_url, api_key=cfg.llm_api_key, timeout=cfg.llm_timeout_s,
                      max_retries=0, http_client=http)
        self._client = (anthropic.AsyncAnthropic(auth_token="", default_headers={"Authorization": anthropic.omit}, **kwargs) if claude else
                        AsyncOpenAI(organization="", project="", admin_api_key="", webhook_secret="",
                                    default_headers={"OpenAI-Organization": openai.omit, "OpenAI-Project": openai.omit}, **kwargs))

    async def _check_destination(self, request) -> None:
        if origin(str(request.url)) != self._origin:
            raise LLMFailed("LLM_UNAVAILABLE", "destination_blocked")

    def _authorize(self, messages: list[dict], scope: InputScope | None) -> list[dict]:
        if self.cfg.llm_is_local:
            return messages
        if (scope is not None and self._approve and scope.grades
                and GRADES.issuperset(scope.grades)
                and BASE_FIELDS <= scope.fields):
            try:
                payload = tuple((message["role"], message["content"]) for message in messages)
                if (all(set(message) == {"role", "content"} for message in messages)
                        and all(isinstance(role, str) and isinstance(text, str) for role, text in payload)
                        and self._approve(Transfer(self._origin, self.cfg.llm_provider, self.cfg.llm_model, scope, payload)) is True):
                    return [{"role": role, "content": text} for role, text in payload]
            except Exception:
                raise LLMFailed("LLM_UNAVAILABLE", "egress_approval_error") from None
        raise LLMFailed("LLM_UNAVAILABLE", "egress_not_approved")

    async def _parse(self, messages: list[dict], schema: type[T], meta: dict[str, object] | None = None):
        if self.cfg.llm_provider == "anthropic":
            system, turns = anthropic_messages(messages)
            response = await self._client.messages.parse(
                model=self.cfg.llm_model, system=system, messages=turns, output_format=schema, **self._options)
            tokens_in = getattr(response.usage, "input_tokens", None)
            tokens_out = getattr(response.usage, "output_tokens", None)
            block_types = [getattr(b, "type", None) for b in (getattr(response, "content", None) or ())]
            if meta is not None:
                meta.update(in_tokens=tokens_in, out_tokens=tokens_out, block_types=block_types)
            if response.stop_reason != "end_turn":
                raise LLMFailed("LLM_UNAVAILABLE", "response_not_completed")
            return response.parsed_output, tokens_in, tokens_out, block_types
        response = await self._client.chat.completions.parse(
            model=self.cfg.llm_model, messages=messages, response_format=schema, **self._options)
        tokens_in = getattr(response.usage, "prompt_tokens", None)
        tokens_out = getattr(response.usage, "completion_tokens", None)
        if meta is not None:
            meta.update(in_tokens=tokens_in, out_tokens=tokens_out, block_types=None)
        choice = response.choices[0]
        if self.cfg.llm_provider == "openai" and (choice.finish_reason != "stop" or choice.message.refusal):
            raise LLMFailed("LLM_UNAVAILABLE", "response_not_completed")
        return choice.message.parsed, tokens_in, tokens_out, None

    async def parse(self, messages: list[dict], schema: type[T], *, scope: InputScope | None = None,
                    transmission: Transmission | None = None) -> T:
        messages = self._authorize(messages, scope)
        try:
            async with asyncio.timeout(self.cfg.llm_slot_wait_s):
                await self._slot.acquire()
        except TimeoutError:
            raise LLMFailed("LLM_SATURATED", "slot_wait_timeout") from None
        attempt = transmission if transmission is not None else Transmission()
        meta: dict[str, object] = {"in_tokens": None, "out_tokens": None, "block_types": None}
        try:
            with observe_transmission(attempt):
                async with asyncio.timeout(self.cfg.llm_timeout_s):
                    parsed, _, _, _ = await self._parse(messages, schema, meta)
        except (TimeoutError, openai.APITimeoutError, anthropic.APITimeoutError) as exc:
            raise LLMFailed("LLM_TIMEOUT", type(exc).__name__) from None
        except (openai.APIStatusError, anthropic.APIStatusError) as exc:
            raise LLMFailed("LLM_UNAVAILABLE", f"provider_http_{exc.status_code}") from None
        except LLMFailed:
            raise
        except Exception as exc:
            detail = exc.__cause__.detail if isinstance(exc.__cause__, LLMFailed) else type(exc).__name__
            raise LLMFailed("LLM_UNAVAILABLE", detail) from None
        finally:
            self._slot.release()
            if attempt.latency_s is not None:
                log.info("LLM provider=%s model=%s status=%s elapsed_ms=%.1f input_tokens=%s output_tokens=%s block_types=%s",
                         self.cfg.llm_provider, self.cfg.llm_model, attempt.status_code,
                         attempt.latency_s * 1000, meta["in_tokens"], meta["out_tokens"], meta["block_types"],
                         extra={"event": "qa.llm_transport", "trace_id": scope.trace_id if scope else None})
        if parsed is None:
            raise LLMFailed("LLM_UNAVAILABLE", "structured_output_missing")
        return parsed

    async def warm_up(self) -> None:
        if self.cfg.llm_is_local:
            with observe_transmission(Transmission()):
                async with asyncio.timeout(self.cfg.llm_timeout_s):
                    await self._client.chat.completions.create(
                        model=self.cfg.llm_model, messages=[{"role": "user", "content": "준비"}], max_tokens=1, temperature=0)

    async def close(self) -> None:
        await self._client.close()
