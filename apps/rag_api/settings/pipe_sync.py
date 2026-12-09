"""APP → PIPE 내부 설정 동기화 HTTPS 클라이언트(계획 v0.5 4절 E · 결정 4 `(나)`).

`rag_shared.internal_http.internal_https_client` 를 재사용하며, 실패 · 타임아웃 · 미설정 시
예외를 전파하지 않고 `"unreachable"` 을 반환해 DB 팩 전환을 되돌리지 않습니다.
"""
import asyncio
import logging
from typing import Literal

import httpx

from rag_api.shared.config import Config
from rag_shared.internal_http import (
    SETTINGS_SYNC_PATH,
    SETTINGS_SYNC_TOKEN_HEADER,
    internal_https_client,
    normalize_internal_token,
)

log = logging.getLogger(__name__)

SyncOp = Literal["reload", "probe"]
PipeSyncState = Literal["synced", "stale", "unreachable"]


class PipeSyncClient:
    """`POST /internal/v1/settings/sync` 호출기(토큰 값은 로그에 남기지 않음)."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        token: str,
        timeout_s: float = 3.0,
        owns_client: bool = False,
    ) -> None:
        self._client = client
        self._token = normalize_internal_token(token, "APP_PIPE_SYNC_TOKEN")
        self._timeout_s = timeout_s
        self._owns_client = owns_client

    @classmethod
    def from_config(cls, cfg: Config) -> "PipeSyncClient | None":
        if not cfg.pipe_sync_enabled():
            return None
        client = internal_https_client(
            cfg.app_pipe_sync_origin,
            cfg.app_pipe_sync_ca_file.strip(),
            setting="APP_PIPE_SYNC_ORIGIN",
            timeout=cfg.pipe_sync_timeout_s,
        )
        token = normalize_internal_token(cfg.app_pipe_sync_token, "APP_PIPE_SYNC_TOKEN")
        return cls(client, token=token, timeout_s=cfg.pipe_sync_timeout_s, owns_client=True)

    async def sync(self, op: SyncOp, target_version: int) -> PipeSyncState:
        try:
            async with asyncio.timeout(self._timeout_s):
                response = await self._client.post(
                    SETTINGS_SYNC_PATH,
                    json={"op": op},
                    headers={SETTINGS_SYNC_TOKEN_HEADER: self._token},
                    timeout=self._timeout_s,
                )
        except Exception as e:
            log.warning(
                "PIPE 내부 설정 동기화 호출 실패(%s): %s",
                op,
                type(e).__name__,
                extra={"event": "settings.pipe_sync_failed", "code": type(e).__name__},
            )
            return "unreachable"
        if response.status_code != 200:
            log.warning(
                "PIPE 내부 설정 동기화 비정상 응답(%s): HTTP %d",
                op,
                response.status_code,
                extra={"event": "settings.pipe_sync_failed", "code": f"HTTP_{response.status_code}"},
            )
            return "unreachable"
        try:
            data = response.json()
        except ValueError:
            log.warning(
                "PIPE 내부 설정 동기화 JSON 파싱 실패(%s)",
                op,
                extra={"event": "settings.pipe_sync_failed", "code": "INVALID_JSON"},
            )
            return "unreachable"
        if (
            not isinstance(data, dict)
            or not isinstance(data.get("active_pack"), str)
            or type(data.get("version")) is not int
        ):
            log.warning(
                "PIPE 내부 설정 동기화 응답 형식 오류(%s)",
                op,
                extra={"event": "settings.pipe_sync_failed", "code": "INVALID_BODY"},
            )
            return "unreachable"
        return "synced" if data["version"] >= target_version else "stale"

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()


async def sync_pipe(client, op: SyncOp, target_version: int) -> PipeSyncState:
    """클라이언트 미설정 또는 호출 예외 시 거짓 `synced` 없이 `"unreachable"` 을 돌려줍니다."""
    if client is None:
        return "unreachable"
    try:
        state = await client.sync(op, target_version)
    except Exception as e:
        log.warning(
            "PIPE 내부 설정 동기화 어댑터 오류(%s): %s",
            op,
            type(e).__name__,
            extra={"event": "settings.pipe_sync_failed", "code": type(e).__name__},
        )
        return "unreachable"
    return state if state in ("synced", "stale", "unreachable") else "unreachable"
