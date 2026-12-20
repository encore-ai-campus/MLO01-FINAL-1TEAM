"""PIPE 내부 설정 동기화 경로(`POST /internal/v1/settings/sync`, 계획 v0.5 4절 E · 결정 4 `(나)`).

외부 OpenAPI 비노출(`include_in_schema=False`), `PIPE_SETTINGS_SYNC_TOKEN` 미설정 시 fail-closed `404`,
설정 시 `X-Internal-Sync-Token` 헤더를 상수 시간(`hmac.compare_digest`) 검증합니다(토큰 값 로그 금지).
"""
import hmac
import logging
from typing import Literal

from fastapi import APIRouter, Body, Depends, Request, Response
from pydantic import BaseModel, ConfigDict

from rag_pipeline.settings_snapshot import load_pipe_snapshot
from rag_shared.errors import ApiError, CheckFailed
from rag_shared.internal_http import SETTINGS_SYNC_PATH, SETTINGS_SYNC_TOKEN_HEADER, normalize_internal_token

log = logging.getLogger(__name__)
router = APIRouter()


class SyncRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    op: Literal["reload", "probe"] = "reload"


async def _require_sync_token(request: Request) -> None:
    cfg = getattr(request.app.state, "cfg", None)
    expected = normalize_internal_token(
        getattr(cfg, "pipe_settings_sync_token", "") or "",
        "PIPE_SETTINGS_SYNC_TOKEN",
    )
    if not expected:
        raise ApiError(404, "NOT_FOUND", "요청한 경로를 찾을 수 없습니다.")
    presented = request.headers.get(SETTINGS_SYNC_TOKEN_HEADER, "")
    if not presented or not hmac.compare_digest(presented.encode("utf-8"), expected.encode("utf-8")):
        log.warning("PIPE 내부 설정 동기화 토큰 검증 실패", extra={"event": "settings.sync_auth_failed"})
        raise ApiError(401, "UNAUTHENTICATED", "내부 설정 동기화 인증이 필요합니다.")


@router.post(SETTINGS_SYNC_PATH, include_in_schema=False, dependencies=[Depends(_require_sync_token)])
async def sync_settings(
    request: Request,
    response: Response,
    body: SyncRequest = Body(default_factory=SyncRequest),
) -> dict[str, str | int | dict[str, int]]:
    if body.op == "reload":
        pool = getattr(request.app.state, "pool", None)
        if pool is None:
            raise ApiError(503, "SERVICE_UNAVAILABLE", "설정 스냅샷을 갱신할 수 없습니다.") from CheckFailed(
                "PIPE DB 풀이 없음"
            )
        async with pool.acquire() as conn:
            snap = await load_pipe_snapshot(conn, current=getattr(request.app.state, "settings_snapshot", None))
        request.app.state.settings_snapshot = snap
    else:
        snap = getattr(request.app.state, "settings_snapshot", None)
        if snap is None:
            raise ApiError(503, "SERVICE_UNAVAILABLE", "설정 스냅샷을 확인하지 못했습니다.") from CheckFailed(
                "PIPE 설정 스냅샷이 없음"
            )
    response.headers["Cache-Control"] = "no-store"
    return {"active_pack": snap.active_pack, "version": snap.active_packs_version,
            "policy_versions": dict(snap.policy_versions)}
