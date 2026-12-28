"""API 앱(검색 API 계획 3.1). 띄우기: `uvicorn rag_api.main:app` (apps/ 를 import 경로에).

시작할 때 한 번 준비해 `app.state` 에 둡니다: 설정, 질문을 가르는 규칙(rules.yaml), DB 풀, 온톨로지 사전, 부서 표,
qa 부서 정보, 검색 통계(뒤에서 주기 갱신), 임베딩 클라이언트(한 번 미리 부름), KnowledgeEngine,
답변 LLM 클라이언트(LLM_BASE_URL 이 비면 None, qa 가 대체 응답).
인증 제공자가 없으면 모든 요청이 비로그인입니다. 제공자는 공용 인증 의존성에 연결합니다(auth/context.py).
백엔드가 내는 4xx·5xx 는 모두 `{"error": {"code", "message", "trace_id"}}` 입니다(약속서 00 4절).
"""
import asyncio
import logging
import os
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from functools import partial
from typing import Any

import asyncpg
from fastapi import FastAPI
from fastapi.responses import JSONResponse

from rag_api.adapters.rest.routes import admin_router, router
from rag_api.audit.later import drain
from rag_api.auth import setup as local_auth
from rag_api.capture.routes import PATH as CAPTURE_PATH
from rag_api.contracts.common import trace_id
from rag_api.knowledge_engine import term_stats
from rag_api.knowledge_engine.age_backend import verify_age_ready
from rag_api.knowledge_engine.pg_backend import build_search
from rag_api.knowledge_engine.ports import KeywordIndex
from rag_api.qa.versions import app_versions
from rag_api.rules import values as rules
from rag_api.settings import models, ontology
from rag_api.settings.pipe_sync import PipeSyncClient
from rag_api.settings.snapshot import load_app_snapshot, reload_app_snapshot
from rag_api.shared.config import Config
from rag_api.shared.embed_egress import ClosedEmbedder, PolicyCheckedEmbedder
from rag_api.shared.stored_model import follow_stored_model
from rag_shared.embedding import OpenAIEmbeddingClient
from rag_shared import logs, metrics
from rag_shared.account_state import check_readable
from rag_shared.auth_context import AuthResolver, install_auth_resolver
from rag_shared.chunking import Cut, version_chunks
from rag_shared.embed_check import Reference, load_reference, same_model_at_start
from rag_shared.embed_tokens import load_verified_tokenizer
from rag_shared.env_config import origin
from rag_shared.errors import install_error_handlers
from rag_shared.health import remembered
from rag_shared.llm import ApproveTransfer, LLMClient
from rag_shared.llm_policy import TransferPolicy
from rag_shared.rate_settings import settings_path, startup_settings
from rag_shared.rate_limits import create_limiter, watch_policy, watch_settings
from rag_shared.policy_settings import reject_retired_env
from rag_shared.policy_settings.upload_review_permissions import UploadReviewPermissions
from rag_shared.request_limits import RequestLimitsMiddleware
from rag_shared.text_reading.client import text_reader
from rag_shared.text_reading.settings import TextReadingSettings

log = logging.getLogger(__name__)
AUDIT_DRAIN_S = 2.0  # 앱이 끝날 때 남은 쓰기(원문 보기 · 골라 묻기 감사, 답변 기록)를 기다리는 시간 상한. 넘으면 잃은 요청을 알림


def _embeds_as_promised(cfg: Config, reference: Reference, approve: ApproveTransfer | None, pack: str) -> bool:
    """임베딩 서버가 기준과 같은 모델인지. 서버가 답하지 않거나 전송 정책이 막으면 판정하지 않고 참.
    모델을 올리는 첫 호출(약 1초)이 질의 시간 제한(EMBED_TIMEOUT_S)에 걸리지 않게 미리 부르는 것을 겸함."""
    client = OpenAIEmbeddingClient(cfg.embed_base_url, cfg.embed_model, cfg.embed_warmup_timeout_s, cfg.embed_api_key)
    embedder = PolicyCheckedEmbedder(client, cfg, approve=approve)
    return same_model_at_start(partial(embedder.embed_query, pack=pack), reference) is not False


async def _warm_up_llm(llm: LLMClient) -> None:
    """LLM 미리 부르기. 실패해도 시작. 예외 글은 남기지 않음: 종류만."""
    try:
        await llm.warm_up()
    except Exception as e:
        log.warning("LLM 미리 부르기 실패, 그대로 시작: %s", type(e).__name__, extra={"event": "startup.warmup", "code": type(e).__name__})


async def _refresh_term_stats(keyword_index: KeywordIndex, every_s: float, limit_s: float) -> None:
    """검색 통계를 TERM_STATS_REFRESH_S 마다 다시 읽음(qa 계획 3.3). 요청마다 읽지 않음. 실패 · 시간 초과(limit_s)여도 다음 주기에."""
    while True:
        await asyncio.sleep(every_s)
        try:
            await asyncio.wait_for(term_stats.refresh(keyword_index), limit_s)
        except Exception as e:
            log.warning("검색 통계 갱신 실패, 다음 주기에 다시: %s", type(e).__name__,
                        extra={"event": "term_stats.refresh_failed", "code": type(e).__name__})


async def _nothing(conn, at_start: bool = False) -> None:
    """벡터 채널을 쓰지 않는 서버: 저장된 벡터의 모델을 볼 것이 없음."""


async def _refresh_ontology(pool, every_s: float, limit_s: float, look_first: Callable[[Any], Awaitable[None]]) -> None:
    """온톨로지 지문을 ONTOLOGY_REFRESH_S 마다 읽어 올린 사전과 다르면 다시 올림(경계 계약 2.6). 워커 프로세스마다 돎: 사전은 프로세스 메모리.
    `look_first(conn)` 는 같은 주기에 먼저 볼 것(저장된 벡터의 모델). 실패 · 시간 초과(limit_s)여도 다음 주기에(예외 글은 남기지 않음: 종류만)."""
    while True:
        await asyncio.sleep(every_s)
        try:
            async with asyncio.timeout(limit_s), pool.acquire() as conn:
                await look_first(conn)
                await ontology.reload_if_changed(conn)
        except Exception as e:
            log.warning("사전 다시 읽기 실패, 다음 주기에 다시: %s", type(e).__name__,
                        extra={"event": "ontology.refresh_failed", "code": type(e).__name__})


async def _refresh_settings(app: FastAPI, pool, every_s: float, limit_s: float) -> None:
    """DB `system_setting` · `department` 스냅샷을 `SETTINGS_REFRESH_S` 마다 확인해 바뀌면 원자 교체합니다.
    한 번의 시도(연결 얻기 + 읽기)는 limit_s 안에. 읽기 트랜잭션 안에서 연결이 답을 멈추면 되돌리기를 기다리느라 이 작업은
    멈추지만(다른 자리는 기다리지 않음), 연결 얻기에서 멈추면 다음 주기에 다시."""
    while True:
        await asyncio.sleep(every_s)
        try:
            async with asyncio.timeout(limit_s), pool.acquire() as conn:
                await reload_app_snapshot(app, conn)
        except Exception as e:
            log.warning("설정 스냅샷 다시 읽기 실패, 다음 주기에 다시: %s", type(e).__name__,
                        extra={"event": "settings.refresh_failed", "code": type(e).__name__})


def _warn_llm_egress(cfg: Config, policy: TransferPolicy, additional: ApproveTransfer | None, pack: str) -> None:
    """원격 LLM 인데 답변(qa) 전송을 허용할 길이 기동 때 이미 없으면 한 줄(S4-5b-1). 없으면 답변마다 qa.fallback 만 남음.
    등급 · 필드는 요청마다 갈려 보지 않음. invalid 는 정책을 읽을 때 qa.transfer_policy_invalid 가 이미 남음(이벤트는 한 곳에 한 번).
    값은 스킴 · 호스트 · 포트 · 공급자 · 정책 상태만: 주소에 자격 증명 · 쿼리 · 조각이 있으면 설정을 읽을 때 거부됨(origin)."""
    if not cfg.llm_url or cfg.llm_is_local:
        return
    destination = origin(cfg.llm_url)
    if policy.status == "loaded":
        blocked = not any(rule.provider == cfg.llm_provider and rule.origin == destination and "qa" in rule.purposes
                          and pack in rule.packs for rule in policy.rules)
    else:
        blocked = policy.status == "unconfigured" and additional is None
    if blocked:
        log.warning("원격 LLM 으로 답변을 보낼 허용이 없어 답변은 원문 발췌 대체 응답이 됨: %s://%s:%s provider=%s policy=%s",
                    *destination, cfg.llm_provider, policy.status, extra={"event": "startup.llm_egress", "code": policy.status})


def _warn_embed_egress(cfg: Config, policy: TransferPolicy, additional: ApproveTransfer | None, pack: str) -> None:
    """비-루프백 원격 임베딩인데 전송 허용이 기동·팩 전환 시 이미 없으면 경고 1줄(계획 2.4절 계약 6)."""
    if not cfg.vector_channel_enabled or cfg.embed_is_local:
        return
    destination = origin(cfg.embed_base_url, env_name="EMBED_BASE_URL")
    if policy.status == "loaded":
        blocked = not any(rule.provider == "compatible" and rule.origin == destination and "embedding" in rule.purposes
                          and pack in rule.packs and "D" in rule.grades and "question" in rule.fields
                          for rule in policy.rules)
    else:
        blocked = policy.status == "unconfigured" and additional is None
    if blocked:
        log.warning("원격 임베딩 전송 허용이 없어 검색은 키워드 대체 동작이 됨: %s://%s:%s policy=%s",
                    *destination, policy.status, extra={"event": "startup.embed_egress", "code": policy.status})


@asynccontextmanager
async def lifespan(app: FastAPI):
    logs.setup("rag_api")
    reject_retired_env()
    startup_settings()  # 호출 한도 파일이 없거나 틀리면 DB 에 붙기 전에 멈춤
    if os.environ.get("ACTIVE_PACKS"):
        log.warning("ACTIVE_PACKS 환경 변수는 더 이상 사용하지 않으며 무시됩니다(DB system_setting('active_packs') 사용)",
                    extra={"event": "startup.deprecated_env", "code": "ACTIVE_PACKS"})
    cfg = Config.from_env()
    text_reading = TextReadingSettings.from_env()
    policy = cfg.llm_transfer_policy
    # 없거나 판이 다르면(SHA-256) DB 에 붙기 전에 멈춤(계약 3.4: 900자 추정으로 대신하지 않음)
    tokenizer = load_verified_tokenizer(cfg.embed_tokenizer_path, cfg.embed_tokenizer_sha256)
    app.state.rules = rules.load(cfg.rules_path)  # 빠진 키면 DB 에 붙기 전에 멈춤
    embed_reference = load_reference(cfg.embed_reference_path)
    # DB 의 시간대 없는 TIMESTAMP 는 한국 시각(경계 계약 v0.28 1.1). 설치의 DB 기본 시간대 설정이 빠져도 같게 연결에도 정함
    pool = await asyncpg.create_pool(cfg.database_url, min_size=cfg.db_pool_size, max_size=cfg.db_pool_size,
                                     timeout=cfg.db_connect_timeout_s, server_settings={"timezone": "Asia/Seoul"})
    refreshers: list[asyncio.Task] = []
    llm = None
    owned_pipe_sync: PipeSyncClient | None = None
    try:
        app.state.rate_limiter = await create_limiter(pool, publisher=True)
        if app.state.rate_limiter is not None:
            refreshers.append(asyncio.create_task(watch_policy(app.state.rate_limiter)))
            refreshers.append(asyncio.create_task(watch_settings(app.state.rate_limiter, settings_path(), startup_settings())))
        async with pool.acquire() as conn:
            if cfg.graph_backend == "age":
                await verify_age_ready(conn, cfg.age_graph_name)
            await check_readable(conn, grants=True)
            await ontology.reload_if_changed(conn)  # 시작 때 한 번, 뒤로는 `_refresh_ontology` 가 지문을 봄
            snap = await load_app_snapshot(conn)
        embed_approval = policy.approval(app.state.llm_approval)
        if cfg.vector_channel_enabled and not await asyncio.to_thread(_embeds_as_promised, cfg, embed_reference, embed_approval, snap.active_pack):
            embedder, look_at_model = ClosedEmbedder(), _nothing
        else:
            raw_embedder = OpenAIEmbeddingClient(cfg.embed_base_url, cfg.embed_model, cfg.embed_timeout_s, cfg.embed_api_key)
            embedder = PolicyCheckedEmbedder(raw_embedder, cfg, approve=embed_approval)
            look_at_model = partial(follow_stored_model, embedder=embedder, reference_sha256=embed_reference.digest) if cfg.vector_channel_enabled else _nothing
        async with pool.acquire() as conn:
            await look_at_model(conn, at_start=True)
        search = build_search(pool, embedder, cfg)
        await term_stats.refresh(search.keyword)

        def on_pack_change(new_pack: str) -> None:
            _warn_llm_egress(cfg, policy, app.state.llm_approval, new_pack)
            _warn_embed_egress(cfg, policy, app.state.llm_approval, new_pack)
        app.state.cfg, app.state.pool, app.state.account_timeout_s = cfg, pool, cfg.db_connect_timeout_s
        app.state.reads_dept_grants = True  # 한시로 열린 부서는 이 앱에서만 들음(접수 앱은 읽지 않음)
        app.state.split_version = lambda version: version_chunks(  # 신고 상세: 정리된 근거 조각
            version, Cut(tokenizer, cfg.embed_max_tokens, app.state.settings_snapshot.index_profile.chunking))
        app.state.versions = await asyncio.to_thread(app_versions, cfg)  # 답변 기록에 적음
        app.state.settings_snapshot = snap
        app.state.on_pack_change = on_pack_change
        injected_pipe_sync = getattr(app.state, "_injected_pipe_sync_client", None)
        if injected_pipe_sync is not None:
            app.state.pipe_sync_client = injected_pipe_sync
        else:
            owned_pipe_sync = PipeSyncClient.from_config(cfg)
            app.state.pipe_sync_client = owned_pipe_sync
        app.state.engine, app.state.archive = search.engine, search.archive
        async with pool.acquire() as conn:
            await models.follow(app.state, conn)
        app.state.text_reader = text_reader(text_reading)
        log.info("캡처로 묻기의 글자 읽기 서버: %s", "있음" if app.state.text_reader else "없음(기능이 꺼짐)", extra={"event": "startup.text_reading"})
        app.state.llm = llm = LLMClient(cfg, approve=policy.approval(app.state.llm_approval)) if cfg.llm_url else None
        on_pack_change(snap.active_pack)
        if llm and cfg.llm_is_local:  # 첫 답변이 모델 올리기로 20초를 넘겨 대체 응답이 되지 않게 미리 부름(4단계 검토 P2-2). 실패해도 시작
            await _warm_up_llm(llm)
        # 한 번의 시도 상한 = max(그 주기, DB 연결 시간 제한): 새 설정 없이 멈춘 연결에서 풀려 다음 주기에 다시
        refreshers.extend((
            asyncio.create_task(_refresh_term_stats(search.keyword, cfg.term_stats_refresh_s,
                                                    max(cfg.term_stats_refresh_s, cfg.db_connect_timeout_s))),
            asyncio.create_task(_refresh_ontology(pool, cfg.ontology_refresh_s,
                                                  max(cfg.ontology_refresh_s, cfg.db_connect_timeout_s), look_at_model)),
            asyncio.create_task(_refresh_settings(app, pool, cfg.settings_refresh_s,
                                                  max(cfg.settings_refresh_s, cfg.db_connect_timeout_s))),
        ))
        async with local_auth.lifespan(app):
            yield
    finally:
        for task in refreshers:
            task.cancel()
        # 작업마다 suppress(CancelledError) 로 기다리면 바깥 취소(종료 시간 상한)를 삼키고 남은 작업을 끝없이 기다림.
        # gather 는 바깥 취소를 모든 작업에 전하고, 작업 쪽 CancelledError 는 값으로 받음
        await asyncio.gather(*refreshers, return_exceptions=True)
        if llm:
            await llm.close()
        if app.state.text_reader is not None:
            await app.state.text_reader.close()
        if owned_pipe_sync is not None:
            await owned_pipe_sync.close()
        await drain(AUDIT_DRAIN_S)  # 풀을 닫기 전에: 남은 감사 줄이 닫힌 풀에 쓰이지 않게
        await pool.close()


def create_app(*, auth_resolver: AuthResolver | None = None,
               llm_approval: ApproveTransfer | None = None, mcp_auth_resolver: AuthResolver | None = None,
               pipe_sync_client=None, upload_review_policy: UploadReviewPermissions | None = None) -> FastAPI:
    app = FastAPI(title="rag_api", lifespan=lifespan)
    app.state.llm_approval = llm_approval
    app.state.text_reader = None
    app.state._injected_pipe_sync_client = pipe_sync_client
    app.state.pipe_sync_client = pipe_sync_client
    if upload_review_policy is not None:  # 시험 통로: 설정 스냅샷의 upload_review_permissions 를 덮음(workflow_policy.upload_review_policy)
        app.state.upload_review_policy = upload_review_policy
    app.include_router(router)
    app.include_router(admin_router)
    install_error_handlers(app, trace_id)
    local_auth.install(app)
    # 본문 크기 상한도 여기서만. FastAPI(max_body_size=…)를 적으면 라우트마다 물려받아 회사 한도를 덮음
    app.add_middleware(RequestLimitsMiddleware, own_size={router.prefix + CAPTURE_PATH: ("capture", "max_bytes")})
    metrics.install(app, metrics.API)  # 뒤에 더한 것이 바깥: 본문 크기로 끊은 413 도 셈
    app.add_middleware(logs.TraceLogs, trace_id=trace_id)
    if auth_resolver is not None:
        install_auth_resolver(app, auth_resolver)
    if mcp_auth_resolver is not None:
        from rag_api.adapters.mcp.endpoint import install_mcp

        install_mcp(app, mcp_auth_resolver)

    async def ask_db() -> None:
        """요청이 쓰는 풀에서 빌리지 않음: 풀이 가득 찬 것은 DB 가 죽은 것이 아님."""
        try:
            conn = await asyncpg.connect(app.state.cfg.database_url)
        except asyncpg.TooManyConnectionsError:  # 자리가 없다고 DB 가 답한 것
            return
        try:
            await conn.fetchval("SELECT 1")
        finally:
            conn.terminate()  # 멈춘 DB 는 close() 에도 답하지 않음
    db_answers = remembered(ask_db)

    @app.get("/health", include_in_schema=False)
    async def health() -> JSONResponse:
        if await db_answers():
            return JSONResponse({"status": "ok"}, headers={"Cache-Control": "no-store"})
        return JSONResponse({"status": "unavailable", "reason": ["db"]}, 503, headers={"Cache-Control": "no-store"})

    return app


app = create_app()
