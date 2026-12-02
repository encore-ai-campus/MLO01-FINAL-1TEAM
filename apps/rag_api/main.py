"""API 앱(검색 API 계획 3.1). 띄우기: `uvicorn rag_api.main:app` (apps/ 를 import 경로에).

시작할 때 한 번 준비해 `app.state` 에 둡니다: 설정, 규칙 문구(rules.yaml), DB 풀, 온톨로지 사전, 부서 표,
qa 부서 정보, 검색 통계(뒤에서 주기 갱신), 임베딩 클라이언트(한 번 미리 부름), KnowledgeEngine,
답변 LLM 클라이언트(LLM_BASE_URL 이 비면 None, qa 가 대체 응답).
AUTH_PUBLIC_ORIGIN을 설정하면 로그인과 세션 검증을 연결합니다.
백엔드가 내는 4xx·5xx 는 모두 `{"error": {"code", "message", "trace_id"}}` 입니다(약속서 00 4절).
"""
import asyncio
import contextlib
import logging
import os
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

import asyncpg
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from rag_api.adapters.rest.routes import router
from rag_api.auth.login import LoginService
from rag_api.auth import routes as login_routes
from rag_shared.auth_context import get_auth_context
from rag_api.contracts.common import trace_id
from rag_api.documents import service as documents
from rag_api.knowledge_engine import term_stats
from rag_api.knowledge_engine.engine import KnowledgeEngine
from rag_api.rules import values as rules
from rag_api.settings import departments, ontology
from rag_api.shared.config import Config
from rag_shared.embedding import OpenAIEmbeddingClient
from rag_api.shared.llm import LLMClient
from rag_shared.errors import install_error_handlers

log = logging.getLogger(__name__)
# 본문 크기 상한: 받는 도중에 끊고 413(약속서 00 4.2). 라우트를 정의할 때 정해져 설정이 아닌 상수. 더 큰 상한이 필요한 라우트는 라우트에 따로
MAX_BODY_BYTES = 64 * 1024
AUDIT_DRAIN_S = 2.0  # 앱이 끝날 때 남은 감사 쓰기(원문 보기)를 기다리는 시간 상한. 넘으면 그 줄은 잃음


def _warm_up(cfg: Config) -> None:
    """모델을 올리는 첫 호출(약 1초)이 질의 시간 제한(EMBED_TIMEOUT_S)에 걸리지 않게 미리 부름. 실패해도 시작."""
    try:
        OpenAIEmbeddingClient(cfg.embed_base_url, cfg.embed_model, cfg.embed_warmup_timeout_s,
                              cfg.embed_api_key).embed_query("준비")
    except Exception as e:
        log.warning("임베딩 미리 부르기 실패, 그대로 시작: %s: %s", type(e).__name__, e)


async def _refresh_term_stats(pool, every_s: float) -> None:
    """검색 통계를 TERM_STATS_REFRESH_S 마다 다시 읽음(qa 계획 3.3). 요청마다 읽지 않음. 실패해도 다음 주기에."""
    while True:
        await asyncio.sleep(every_s)
        try:
            async with pool.acquire() as conn:
                await term_stats.refresh(conn)
        except Exception as e:
            log.warning("검색 통계 갱신 실패, 다음 주기에 다시: %s: %s", type(e).__name__, e)


@asynccontextmanager
async def lifespan(app: FastAPI):
    cfg = Config.from_env()
    pack = departments.active_pack(cfg.active_packs)
    app.state.rules = rules.load(cfg.rules_path)  # 빠진 키면 DB 에 붙기 전에 멈춤
    # DB 의 시간대 없는 TIMESTAMP 는 한국 시각(경계 계약 v0.28 1.1). 설치의 DB 기본 시간대 설정이 빠져도 같게 연결에도 정함
    pool = await asyncpg.create_pool(cfg.database_url, min_size=cfg.db_pool_size, max_size=cfg.db_pool_size,
                                     timeout=cfg.db_connect_timeout_s, server_settings={"timezone": "Asia/Seoul"})
    refresher = llm = auth_pool = None
    try:
        async with pool.acquire() as conn:
            # ponytail: 사전은 시작 때 한 번. 주기 다시 읽기(settings.ontology)는 사전 관리 기능을 만들 때
            await ontology.reload_if_changed(conn)
            dept_names, app.state.qa_departments = await departments.load(conn, pack)
            await term_stats.refresh(conn)
        if cfg.vector_channel_enabled:
            await asyncio.to_thread(_warm_up, cfg)
        embedder = OpenAIEmbeddingClient(cfg.embed_base_url, cfg.embed_model, cfg.embed_timeout_s, cfg.embed_api_key)
        app.state.cfg, app.state.pool, app.state.active_pack, app.state.departments = cfg, pool, pack, dept_names
        app.state.engine = KnowledgeEngine(pool, embedder, cfg)
        # ponytail: 첫 호출의 모델 올리기(개발 약 6초)를 미리 하지 않음. 첫 답변이 시간 초과로 나오면 임베딩처럼 미리 부름
        app.state.llm = llm = LLMClient(cfg) if cfg.llm_base_url else None
        refresher = asyncio.create_task(_refresh_term_stats(pool, cfg.term_stats_refresh_s))
        if app.state.login_origin:
            auth_pool = await asyncpg.create_pool(os.environ["AUTH_DATABASE_URL"], min_size=1,
                                                  max_size=cfg.db_pool_size,
                                                  timeout=cfg.db_connect_timeout_s)
            app.state.login_service = LoginService(auth_pool, app.state.login_hmac_key)
        yield
    finally:
        if auth_pool:
            await auth_pool.close()
        if refresher:
            refresher.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await refresher
        if llm:
            await llm.close()
        with contextlib.suppress(TimeoutError):  # 풀을 닫기 전에: 남은 감사 줄이 닫힌 풀에 쓰이지 않게
            await asyncio.wait_for(documents.drain(), AUDIT_DRAIN_S)
        await pool.close()


def create_app() -> FastAPI:
    app = FastAPI(title="rag_api", lifespan=lifespan, max_body_size=MAX_BODY_BYTES)
    app.state.login_origin = os.environ.get("AUTH_PUBLIC_ORIGIN", "").rstrip("/")
    if app.state.login_origin:
        origin = urlsplit(app.state.login_origin)
        secret = os.environ.get("AUTH_HMAC_KEY", "").encode()
        if (origin.scheme != "https" or not origin.netloc or origin.username or origin.password
                or origin.path or origin.query or origin.fragment or len(secret) < 32
                or not os.environ.get("AUTH_DATABASE_URL")):
            raise RuntimeError("Invalid AUTH_PUBLIC_ORIGIN, AUTH_HMAC_KEY or AUTH_DATABASE_URL")
        app.state.login_hmac_key = secret
        app.dependency_overrides[get_auth_context] = login_routes.authenticated_context
        app.include_router(login_routes.router)
        app.mount("/login-assets", StaticFiles(directory=login_routes.ASSETS), name="login-assets")
    app.include_router(router)
    install_error_handlers(app, trace_id)
    return app


app = create_app()
