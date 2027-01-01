"""Structured generation with a shared slot, timeout and outbound boundary."""
import asyncio
import logging
import os
import time
from typing import TypeVar

import anthropic
import httpx
import openai
import pydantic
from openai import AsyncOpenAI

from rag_shared import metrics
from rag_shared.llm_config import LLMConfig
from rag_shared.env_config import origin
from rag_shared.llm_policy import ApproveTransfer, BASE_FIELDS, GRADES, REQUIRED_FIELDS, InputScope, Purpose, Transfer
from rag_shared.llm_transport import MeasuredTransport, Transmission, observe_transmission
from rag_shared.server_state import ServerState

T = TypeVar("T", bound=pydantic.BaseModel)
log = logging.getLogger(__name__)


class LLMFailed(Exception):
    def __init__(self, code: str, detail: str, *, sent: bool = False):
        super().__init__(f"{code}: {detail}")
        self.code, self.detail, self.sent = code, detail, sent  # sent: 보낸 글이 밖으로 나간 뒤의 실패


def anthropic_messages(messages: list[dict]) -> tuple[str, list[dict]]:
    system = "\n\n".join(message["content"] for message in messages if message["role"] == "system")
    return system, [message for message in messages if message["role"] != "system"]


async def _check_before_sending(scope: InputScope | None) -> None:
    if scope is not None and scope.before_send is not None:
        await scope.before_send()


class LLMClient:
    def __init__(self, cfg: LLMConfig, *, approve: ApproveTransfer | None = None, transport=None):
        self.cfg, self._approve = cfg, approve
        self.server: ServerState | None = None  # 이 LLM 을 돌리는 엔진의 상태. 앱이 넣음. 없으면(밖의 유료 서버 · 명령) 늘 부름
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

    def policy_allows_field(
        self,
        purpose: Purpose,
        pack: str,
        grades: tuple[str | None, ...],
        field_name: str,
        *,
        fields: frozenset[str] | None = None,
    ) -> bool:
        """로드된 TransferPolicy만으로 필드 전송 허용 여부를 순수 판별합니다(커스텀 approve 콜백 미호출).

        - 로컬 LLM: 항상 허용.
        - loaded 정책: 단일 Rule이 purpose·pack·grades·(fields | {field_name})을 모두 승인하는지 확인.
        - invalid 정책: 거부.
        - unconfigured 정책: 커스텀 approve 콜백이 있으면 실제 _authorize()에서 1회 판별하도록 허용, 없으면 거부.
        """
        if self.cfg.llm_is_local:
            return True
        policy = self.cfg.llm_transfer_policy
        if policy.status == "loaded":
            required = (fields | {field_name}) if fields is not None else frozenset({field_name})
            scope = InputScope(purpose, "", pack, grades, required)
            return policy.allows(Transfer(self._origin, self.cfg.llm_provider, self.cfg.llm_model, scope, ()))
        if policy.status == "invalid":
            return False
        return self._approve is not None

    def _authorize(self, messages: list[dict], scope: InputScope | None) -> list[dict]:
        if self.cfg.llm_is_local:
            return messages
        required_fields = BASE_FIELDS if scope is None else REQUIRED_FIELDS.get(scope.purpose, BASE_FIELDS)
        if (scope is not None and self._approve and scope.grades
                and GRADES.issuperset(scope.grades)
                and required_fields <= scope.fields):
            try:
                payload = tuple((message["role"], message["content"]) for message in messages)
                if (all(set(message) == {"role", "content"} for message in messages)
                        and all(isinstance(role, str) and isinstance(text, str) for role, text in payload)
                        and self._approve(Transfer(self._origin, self.cfg.llm_provider, self.cfg.llm_model, scope, payload)) is True):
                    return [{"role": role, "content": text} for role, text in payload]
            except Exception:
                raise LLMFailed("LLM_UNAVAILABLE", "egress_approval_error") from None
        raise LLMFailed("LLM_UNAVAILABLE", "egress_not_approved")

    def _effective_options(self, *, max_tokens: int | None = None, disable_thinking: bool = False) -> dict[str, object]:
        opts = dict(self._options)
        provider = self.cfg.llm_provider
        if max_tokens is not None:
            if provider == "openai":
                opts.pop("max_tokens", None)
                opts["max_completion_tokens"] = max_tokens
            else:
                opts["max_tokens"] = max_tokens
        if disable_thinking:
            if provider == "anthropic":
                if "thinking" in opts:
                    opts["thinking"] = {"type": "disabled"}
            else:
                opts.pop("reasoning_effort", None)
        return opts

    async def _parse(self, messages: list[dict], schema: type[T], meta: dict[str, object] | None = None, *,
                     timeout_s: float | None = None, max_tokens: int | None = None, disable_thinking: bool = False):
        opts = self._effective_options(max_tokens=max_tokens, disable_thinking=disable_thinking)
        if timeout_s is not None:
            opts["timeout"] = timeout_s
        if self.cfg.llm_provider == "anthropic":
            system, turns = anthropic_messages(messages)
            response = await self._client.messages.parse(
                model=self.cfg.llm_model, system=system, messages=turns, output_format=schema, **opts)
            tokens_in = getattr(response.usage, "input_tokens", None)
            tokens_out = getattr(response.usage, "output_tokens", None)
            block_types = [getattr(b, "type", None) for b in (getattr(response, "content", None) or ())]
            if meta is not None:
                meta.update(in_tokens=tokens_in, out_tokens=tokens_out, block_types=block_types)
            if response.stop_reason != "end_turn":
                raise LLMFailed("LLM_UNAVAILABLE", "response_not_completed")
            return response.parsed_output, tokens_in, tokens_out, block_types
        response = await self._client.chat.completions.parse(
            model=self.cfg.llm_model, messages=messages, response_format=schema, **opts)
        tokens_in = getattr(response.usage, "prompt_tokens", None)
        tokens_out = getattr(response.usage, "completion_tokens", None)
        if meta is not None:
            meta.update(in_tokens=tokens_in, out_tokens=tokens_out, block_types=None)
        choice = response.choices[0]
        if self.cfg.llm_provider == "openai" and (choice.finish_reason != "stop" or choice.message.refusal):
            raise LLMFailed("LLM_UNAVAILABLE", "response_not_completed")
        return choice.message.parsed, tokens_in, tokens_out, None

    async def parse(self, messages: list[dict], schema: type[T], *, scope: InputScope | None = None,
                    transmission: Transmission | None = None, timeout_s: float | None = None,
                    max_tokens: int | None = None, disable_thinking: bool = False) -> T:
        metrics.llm_called()
        messages = self._authorize(messages, scope)
        if self.server is not None and not self.server.alive:
            raise LLMFailed("LLM_UNAVAILABLE", "server_down")
        waiting = time.monotonic()
        try:
            async with asyncio.timeout(self.cfg.llm_slot_wait_s):
                await self._slot.acquire()
        except TimeoutError:
            raise LLMFailed("LLM_SATURATED", "slot_wait_timeout") from None
        finally:
            metrics.llm_slot_waited(time.monotonic() - waiting)
        attempt = transmission if transmission is not None else Transmission()
        meta: dict[str, object] = {"in_tokens": None, "out_tokens": None, "block_types": None}
        effective_timeout = self.cfg.llm_timeout_s if timeout_s is None else timeout_s
        try:
            with observe_transmission(attempt):
                async with asyncio.timeout(effective_timeout):
                    await _check_before_sending(scope)
                    parsed, _, _, _ = await self._parse(
                        messages, schema, meta,
                        timeout_s=timeout_s, max_tokens=max_tokens, disable_thinking=disable_thinking,
                    )
        except (TimeoutError, openai.APITimeoutError, anthropic.APITimeoutError) as exc:
            if timeout_s is None:  # 부른 쪽이 짧게 정한 상한(질문 바꾸기)을 넘긴 것은 서버가 죽은 것이 아님
                self._suspect()
            raise LLMFailed("LLM_TIMEOUT", type(exc).__name__, sent=attempt.left) from None
        except (openai.APIStatusError, anthropic.APIStatusError) as exc:
            if exc.status_code >= 500:
                self._suspect()
            raise LLMFailed("LLM_UNAVAILABLE", f"provider_http_{exc.status_code}", sent=True) from None
        except LLMFailed as exc:  # 답을 받은 뒤의 실패
            exc.sent = attempt.left
            raise
        except Exception as exc:
            if isinstance(exc, (openai.APIConnectionError, anthropic.APIConnectionError)):
                self._suspect()
            detail = exc.__cause__.detail if isinstance(exc.__cause__, LLMFailed) else type(exc).__name__
            raise LLMFailed("LLM_UNAVAILABLE", detail, sent=attempt.left) from None
        finally:
            self._slot.release()
            if attempt.latency_s is not None:
                log.info("LLM provider=%s model=%s status=%s elapsed_ms=%.1f input_tokens=%s output_tokens=%s block_types=%s",
                         self.cfg.llm_provider, self.cfg.llm_model, attempt.status_code,
                         attempt.latency_s * 1000, meta["in_tokens"], meta["out_tokens"], meta["block_types"],
                         extra={"event": "qa.llm_transport", "trace_id": scope.trace_id if scope else None})
        if parsed is None:
            raise LLMFailed("LLM_UNAVAILABLE", "structured_output_missing", sent=True)
        return parsed

    def _suspect(self) -> None:
        if self.server is not None:
            self.server.suspect()

    async def warm_up(self) -> None:
        if self.cfg.llm_is_local:
            with observe_transmission(Transmission()):
                async with asyncio.timeout(self.cfg.llm_timeout_s):
                    await self._client.chat.completions.create(
                        model=self.cfg.llm_model, messages=[{"role": "user", "content": "준비"}], max_tokens=1, temperature=0)

    async def close(self) -> None:
        await self._client.close()
