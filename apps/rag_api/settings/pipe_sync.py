"""APP → PIPE 내부 설정 동기화 HTTPS 클라이언트(계획 v0.5 4절 E · 결정 4 `(나)`).

`rag_shared.internal_http.internal_https_client` 를 재사용하며, 실패 · 타임아웃 · 미설정 시
예외를 전파하지 않고 `"unreachable"` 을 반환해 DB 팩 전환을 되돌리지 않습니다.
"""
import asyncio
import logging
from typing import Literal

import httpx

from rag_api.shared.config import Config
from rag_shared import metrics
from rag_shared.engine_health import refuse_5xx
from rag_shared.internal_http import (
    SETTINGS_SYNC_PATH,
    SETTINGS_SYNC_TOKEN_HEADER,
    internal_https_client,
    normalize_internal_token,
)
from rag_shared.server_state import ServerState

log = logging.getLogger(__name__)

SyncOp = Literal["reload", "probe"]
PipeSyncState = Literal["synced", "stale", "unreachable"]


def _sync_failed(msg: str, *args: object, code: str) -> PipeSyncState:
    log.warning(msg, *args, extra={"event": "settings.pipe_sync_failed", "code": code})
    return "unreachable"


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
        self.server: ServerState | None = None  # 접수 앱의 상태. 앱이 넣음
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
        return cls(client, token=cfg.app_pipe_sync_token, timeout_s=cfg.pipe_sync_timeout_s, owns_client=True)

    async def _post(self, op: SyncOp, **headers: str) -> httpx.Response:
        async with asyncio.timeout(self._timeout_s):
            return await self._client.post(
                SETTINGS_SYNC_PATH,
                json={"op": op},
                headers={SETTINGS_SYNC_TOKEN_HEADER: self._token, **headers},
                timeout=self._timeout_s,
            )

    async def ask(self) -> None:
        """접수 앱이 답하는지만."""
        refuse_5xx(await self._post("probe", **{metrics.CHECK: "1"}))

    async def sync(self, op: SyncOp, target_version: int, policy_key: str | None = None) -> PipeSyncState:
        """`policy_key` 가 없으면 활성 팩 판, 있으면 PIPE 가 그 정책 키에 실제로 쓰는 판(`policy_versions`)을 견줌."""
        if self.server is not None and not self.server.alive:
            return _sync_failed("PIPE 가 죽어 있어 내부 설정 동기화를 부르지 않음(%s)", op, code="DOWN")
        try:
            response = await self._post(op)
        except Exception as e:
            self._suspect()
            return _sync_failed("PIPE 내부 설정 동기화 호출 실패(%s): %s", op, type(e).__name__, code=type(e).__name__)
        if response.status_code != 200:
            if response.status_code >= 500:
                self._suspect()
            return _sync_failed(
                "PIPE 내부 설정 동기화 비정상 응답(%s): HTTP %d", op, response.status_code, code=f"HTTP_{response.status_code}",
            )
        try:
            data = response.json()
        except ValueError:
            return _sync_failed("PIPE 내부 설정 동기화 JSON 파싱 실패(%s)", op, code="INVALID_JSON")
        if (
            not isinstance(data, dict)
            or not isinstance(data.get("active_pack"), str)
            or type(data.get("version")) is not int
        ):
            return _sync_failed("PIPE 내부 설정 동기화 응답 형식 오류(%s)", op, code="INVALID_BODY")
        return "synced" if _applied_version(data, policy_key) >= target_version else "stale"

    def _suspect(self) -> None:
        if self.server is not None:
            self.server.suspect()

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()


def _applied_version(data: dict, policy_key: str | None) -> int:
    if policy_key is None:
        return data["version"]
    versions = data.get("policy_versions")  # 없으면 이 키를 모르는 옛 PIPE → -1 이라 stale
    used = versions.get(policy_key) if isinstance(versions, dict) else None
    return used if type(used) is int else -1


async def sync_pipe(client, op: SyncOp, target_version: int, policy_key: str | None = None) -> PipeSyncState:
    """클라이언트 미설정 또는 호출 예외 시 거짓 `synced` 없이 `"unreachable"` 을 돌려줍니다."""
    if client is None:
        return "unreachable"
    try:
        state = await client.sync(op, target_version, policy_key)
    except Exception as e:
        return _sync_failed("PIPE 내부 설정 동기화 어댑터 오류(%s): %s", op, type(e).__name__, code=type(e).__name__)
    return state if state in ("synced", "stale", "unreachable") else "unreachable"
