"""파이프라인 앱 시작점(`uvicorn rag_pipeline.main:app`). 지금은 통합 적재 API 만.

시작할 때 한 번 준비해 `app.state` 에 둡니다: 설정, 활성 팩, 부서 표(입력 검사), DB 풀(기존 문서 조회 · 적재 큐), 원천 버킷 클라이언트, 접수 기록.
로그인 판정은 인증 모듈(보안 담당)이 공용 인증 의존성에 연결합니다. 제공자가 없으면 늘 비로그인이라 401.
접수 서비스는 APP01에서 LOCAL 세션을 검증합니다. APP 연결 없이 실행한 개발 인스턴스는 익명 요청만 처리합니다.
실행 단위(서버와 같은 이미지의 다른 명령 / 별도 이미지)와 웹 앞단 경로는 인프라가 정합니다(인프라 요청서 2절 3번).
"""
import asyncio
import logging
import os
from contextlib import AsyncExitStack, asynccontextmanager
from functools import partial

import asyncpg
from fastapi import FastAPI, Request

from rag_pipeline import ingestion, internal_sync
from rag_pipeline.auth import app_session_client, ask_app, https_origin, pipeline_auth_context
from rag_pipeline.config import Config
from rag_pipeline.reservation_locks import LOCK_SESSION
from rag_pipeline.server_check import APP, ORIGINAL, briefly, store_probe
from rag_pipeline.settings_snapshot import load_pipe_snapshot, reload_pipe_snapshot
from rag_pipeline.storage import build_original_store, check_store
from rag_shared import logs, metrics
from rag_shared.account_state import check_readable
from rag_shared.auth_context import AuthResolver, install_auth_resolver
from rag_shared.database_gate import DB, DatabaseCheck, RefuseWithoutDatabase, install_health
from rag_shared.embed_tokens import load_verified_tokenizer
from rag_shared.errors import install_error_handlers
from rag_shared.rate_settings import startup_settings
from rag_shared.rate_limits import create_limiter, watch_policy
from rag_shared.policy_settings import reject_retired_env
from rag_shared.policy_settings.upload_review_permissions import UploadReviewPermissions
from rag_shared.request_limits import RequestLimitsMiddleware
from rag_shared.server_state import Probe, ServerStates

log = logging.getLogger(__name__)
HEALTH_PATH = "/healthz"
FORMAT_ERRORS = frozenset({400, 413, 415, 422})


async def _refresh_settings(app: FastAPI, pool, every_s: float) -> None:
    """DB `system_setting('active_packs')` · `department(dept_code, is_active)` 를 주기적으로 확인해 교체합니다.
    한 번의 시도(연결 얻기 + 읽기)는 한 주기 안에: 연결이 응답 없이 멈춰도 다음 주기에 다시(PIPE 설정에는 DB 연결 시간 제한 값이 없음)."""
    while True:
        await asyncio.sleep(every_s)
        try:
            async with asyncio.timeout(every_s), pool.acquire() as conn:
                await reload_pipe_snapshot(app, conn)
        except Exception as e:
            log.warning("파이프라인 설정 스냅샷 다시 읽기 실패, 다음 주기에 다시: %s", type(e).__name__,
                        extra={"event": "settings.refresh_failed", "code": type(e).__name__})


async def _stop_tasks(tasks: list[asyncio.Task]) -> None:
    if not tasks:
        return
    running = list(tasks)
    tasks.clear()
    for task in running:
        task.cancel()
    await asyncio.gather(*running, return_exceptions=True)


@asynccontextmanager
async def lifespan(app: FastAPI):
    from rag_shared.db_contract_v24 import verify_pipeline_release

    logs.setup("rag_pipeline")
    reject_retired_env()
    startup_settings()  # 호출 한도 파일이 없거나 틀리면 DB 에 붙기 전에 멈춤
    if os.environ.get("ACTIVE_PACKS"):
        log.warning("ACTIVE_PACKS 환경 변수는 더 이상 사용하지 않으며 무시됩니다(DB system_setting('active_packs') 사용)",
                    extra={"event": "startup.deprecated_env", "code": "ACTIVE_PACKS"})
    cfg = Config.from_env()
    auth_enabled = cfg.pipe_auth_enabled()  # 셋을 함께 채우거나 함께 비움. 틀리면 여기서 멈춤
    load_verified_tokenizer(cfg.embed_tokenizer_path, cfg.embed_tokenizer_sha256)  # 없거나 판이 다르면 마찬가지로 멈춤(계약 3.4). 조각 처리를 붙일 때 이 값을 씀
    # DB 의 시간대 없는 TIMESTAMP 는 한국 시각(경계 계약 1.1). 설치의 DB 기본 시간대 설정이 빠져도 같게 연결에도 정함(rag_api 와 같음)
    pool = await asyncpg.create_pool(
        cfg.database_url,
        min_size=cfg.db_pool_min_size,
        max_size=cfg.db_pool_max_size,
        server_settings=LOCK_SESSION,
    )
    refreshers: list[asyncio.Task] = []
    original_store = None
    servers: ServerStates | None = None
    try:
        await verify_pipeline_release(pool)
        app.state.account_timeout_s = cfg.auth_timeout_s  # 요청한 사람을 확인하는 시간. APP 에 묻는 것과 같은 값
        app.state.rate_limiter = await create_limiter(pool, publisher=False)
        async with pool.acquire() as conn:
            await check_readable(conn)
            snap = await load_pipe_snapshot(conn)
        app.state.cfg, app.state.pool = cfg, pool
        app.state.settings_snapshot = snap
        app.state.lookup_doc = ingestion.pg_lookup(pool)
        app.state.lookup_previous = ingestion.pg_previous(pool)
        original_store = build_original_store(cfg)
        app.state.original_store = original_store
        # 판 순서 · 판 지정 읽기가 버전 관리에 기댐(pipeline.md §2 시작할 때 확인). 꺼져 있으면 시작하지 않음
        await check_store(original_store, timeout_s=cfg.s3_io_timeout_s)
        app.state.intake = ingestion.PgIntake(pool)  # 작업 · 접수 기록 · 작업 결과 + doc_upload (DB 계정 rag_pipeline)
        if app.state.rate_limiter is not None:
            refreshers.append(asyncio.create_task(watch_policy(app.state.rate_limiter)))
        refreshers.append(asyncio.create_task(_refresh_settings(app, pool, cfg.settings_refresh_s)))
        async with AsyncExitStack() as resources:
            app.state.app_session_client = None
            if auth_enabled:
                app.state.auth_public_origin = https_origin(cfg.auth_public_origin, "PIPE_AUTH_PUBLIC_ORIGIN")
                app.state.app_session_client = await resources.enter_async_context(
                    app_session_client(cfg.auth_app_origin, cfg.auth_ca_file, timeout=cfg.auth_timeout_s))
            app.state.servers = servers = _states(cfg, app.state.app_session_client)
            refreshers.extend(servers.start())
            try:
                yield
            finally:
                await _stop_tasks(refreshers)
    finally:
        await _stop_tasks(refreshers)
        if servers is not None:
            await servers.close()
        if original_store is not None:
            original_store.close()
        await pool.close()


def _states(cfg: Config, app_session_client) -> ServerStates:
    states = ServerStates()
    states.add(DB, DatabaseCheck(cfg.database_url, LOCK_SESSION).probe)
    states.add(ORIGINAL, store_probe(build_original_store(briefly(cfg), max_attempts=1)))
    if app_session_client is not None:
        states.add(APP, Probe(partial(ask_app, app_session_client)))
    return states


def _log_rejected_upload(request: Request, http_status: int, codes: list[str]) -> None:
    """올린 것이 형식 검사에 걸리면 운영 로그에 한 줄. 감사에는 남기지 않음(16차 회신 2절 #1)."""
    path = request.scope["path"].removeprefix(request.scope.get("root_path", ""))
    if path == ingestion.router.prefix and http_status in FORMAT_ERRORS:
        log.info("올린 것을 받지 않음(%d)", http_status,
                 extra={"event": "ingest.rejected", "trace_id": ingestion.trace_id(request), "code": " ".join(codes)})


def create_app(
    *,
    auth_resolver: AuthResolver | None = None,
    upload_review_policy: UploadReviewPermissions | None = None,
) -> FastAPI:
    app = FastAPI(title="rag_pipeline", lifespan=lifespan)
    # 본문 크기 상한은 여기서만(업로드만 더 큼). FastAPI · 라우트의 max_body_size 를 적으면 회사 한도를 덮음
    app.add_middleware(RequestLimitsMiddleware, own_size={ingestion.router.prefix: ("request_limits", "upload_max_bytes")})
    app.add_middleware(RefuseWithoutDatabase, health_path=HEALTH_PATH, trace_id=ingestion.trace_id)
    metrics.install(app, metrics.PIPE)  # 뒤에 더한 것이 바깥: 본문 크기로 끊은 413 도 셈
    if upload_review_policy is not None:  # 시험 통로: 설정 스냅샷의 upload_review_permissions 를 덮음(workflow_policy.upload_review_policy)
        app.state.upload_review_policy = upload_review_policy
    app.add_middleware(logs.TraceLogs, trace_id=ingestion.trace_id)
    app.include_router(ingestion.router)
    app.include_router(internal_sync.router)
    install_error_handlers(app, ingestion.trace_id, on_error=_log_rejected_upload)
    install_auth_resolver(app, auth_resolver or pipeline_auth_context)
    generate = app.openapi

    def openapi() -> dict:  # 조회 · SSE 는 경로 인자뿐이라 나올 수 없는 422 를 FastAPI 가 기본으로 적음 → 뺌
        schema = generate()
        for path in ingestion.JOB_PATHS:
            schema["paths"][path]["get"]["responses"].pop("422", None)
        # FastAPI adds the OpenAPI 3.2 itemSchema for EventSourceResponse under 3.1 too.
        stream = schema["paths"][ingestion.JOB_EVENTS_PATH]["get"]["responses"]["200"]["content"]["text/event-stream"]
        stream.pop("itemSchema", None)
        models = schema["components"]["schemas"]
        models.pop("HTTPValidationError", None)
        models.pop("ValidationError", None)
        return schema
    app.openapi = openapi

    install_health(app, HEALTH_PATH, (DB, ORIGINAL))
    return app


app = create_app()
