"""파이프라인 앱 시작점(`uvicorn rag_pipeline.main:app`). 지금은 통합 적재 API 만.

시작할 때 한 번 준비해 `app.state` 에 둡니다: 설정, 활성 팩, 부서 표(입력 검사), DB 풀(기존 문서 조회 · 적재 큐), 원천 버킷 클라이언트, 접수 기록.
접수 서비스는 APP01에서 LOCAL 세션을 검증합니다. APP 연결 없이 실행한 개발 인스턴스는 익명 요청만 처리합니다.
실행 단위(서버와 같은 이미지의 다른 명령 / 별도 이미지)와 웹 앞단 경로는 인프라가 정합니다(인프라 요청서 2절 3번).
"""
import math
import os
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass

import asyncpg
import boto3
from fastapi import FastAPI

from rag_pipeline import ingestion
from rag_pipeline.auth import app_session_client, https_origin, pipeline_auth_context
from rag_shared import logs
from rag_shared.auth_context import get_auth_context
from rag_shared.embed_tokens import KURE_V3_TOKENIZER_SHA256, load_verified_tokenizer
from rag_shared.errors import install_error_handlers
from rag_shared.packs import active_pack


@dataclass(frozen=True)
class Config:
    """환경 변수(이름은 필드 이름의 대문자). 원천 버킷 접근 키는 boto3 가 `AWS_ACCESS_KEY_ID`·`AWS_SECRET_ACCESS_KEY` 에서 읽음."""
    database_url: str
    active_packs: str
    raw_bucket: str                  # 원천 버킷 이름
    s3_endpoint_url: str | None = None  # RustFS 등. 비우면 AWS S3
    kms_key_id: str | None = None    # 운영 S3 의 SSE-KMS 키. RustFS 시험은 비움
    embed_tokenizer_path: str = ""   # 임베딩 토크나이저 파일. 없으면 시작하지 않음(계약 3.4)
    embed_tokenizer_sha256: str = KURE_V3_TOKENIZER_SHA256  # 그 파일의 기대 SHA-256. 다르면 시작하지 않음
    # 문서 처리 워커(rag_pipeline.worker)만 씀
    embed_base_url: str = "http://localhost:11434/v1"  # OpenAI 호환 임베딩 런타임(경계 계약 3.1)
    embed_model: str = "nlpai-lab/KURE-v3"
    embed_api_key: str = "unused"
    embed_timeout_s: float = 30.0    # 파이프라인 묶음 시간 제한(경계 계약 3.4)
    worker_concurrency: int = 2      # 워커 수 W(pipeline.md §4.8 [제안: 백엔드 시작값])
    embed_slots: int = 1             # 파이프라인 전체 동시 임베딩 묶음 상한 C(§4.8)
    auth_app_origin: str = ""
    auth_public_origin: str = ""
    auth_ca_file: str = ""

    def __post_init__(self):
        # 0 이면 워커 없이 바로 끝나거나(W) 임베딩 슬롯을 끝없이 기다림(C). 시간 제한 0·음수는 묶음마다 실패, inf 는 상한 없음
        for name, value in (("WORKER_CONCURRENCY", self.worker_concurrency), ("EMBED_SLOTS", self.embed_slots)):
            if value < 1:
                raise ValueError(f"{name}: 1 이상이어야 합니다 ({value})")
        if not 0 < self.embed_timeout_s < math.inf:  # nan 은 비교가 거짓이라 여기서 걸림
            raise ValueError(f"PIPELINE_EMBED_TIMEOUT_S: 0 보다 큰 유한한 값이어야 합니다 ({self.embed_timeout_s})")

    @classmethod
    def from_env(cls) -> "Config":
        e = os.environ.get

        def number(name: str, typ: type, default):  # int("abc") 의 글에는 변수 이름이 없어 이름을 붙임. 빈 값도 거부
            raw = e(name)
            try:
                return default if raw is None else typ(raw)
            except ValueError:
                raise ValueError(f"{name}: {'정수' if typ is int else '수'}여야 합니다 ({raw!r})") from None
        return cls(os.environ["DATABASE_URL"], os.environ["ACTIVE_PACKS"], os.environ["RAW_BUCKET"],
                   e("S3_ENDPOINT_URL") or None, e("KMS_KEY_ID") or None,
                   e("EMBED_TOKENIZER_PATH", ""), e("EMBED_TOKENIZER_SHA256", KURE_V3_TOKENIZER_SHA256),
                   e("EMBED_BASE_URL", cls.embed_base_url), e("EMBED_MODEL", cls.embed_model), e("EMBED_API_KEY", cls.embed_api_key),
                   number("PIPELINE_EMBED_TIMEOUT_S", float, cls.embed_timeout_s),
                   number("WORKER_CONCURRENCY", int, cls.worker_concurrency), number("EMBED_SLOTS", int, cls.embed_slots),
                   auth_app_origin=e("PIPE_AUTH_APP_ORIGIN", ""),
                   auth_public_origin=e("PIPE_AUTH_PUBLIC_ORIGIN", ""),
                   auth_ca_file=e("PIPE_AUTH_CA_FILE", ""))


@asynccontextmanager
async def lifespan(app: FastAPI):
    from rag_shared.db_contract_v24 import verify_pipeline_release

    logs.setup("rag_pipeline")
    cfg = Config.from_env()
    auth_settings = (cfg.auth_app_origin, cfg.auth_public_origin, cfg.auth_ca_file)
    auth_enabled = any(auth_settings)
    if auth_enabled and not all(auth_settings):
        raise ValueError("Set PIPE_AUTH_APP_ORIGIN, PIPE_AUTH_PUBLIC_ORIGIN and PIPE_AUTH_CA_FILE together")
    pack = active_pack(cfg.active_packs)  # 틀리면 DB 에 붙기 전에 멈춤
    load_verified_tokenizer(cfg.embed_tokenizer_path, cfg.embed_tokenizer_sha256)  # 없거나 판이 다르면 마찬가지로 멈춤(계약 3.4). 조각 처리를 붙일 때 이 값을 씀
    # DB 의 시간대 없는 TIMESTAMP 는 한국 시각(경계 계약 1.1). 설치의 DB 기본 시간대 설정이 빠져도 같게 연결에도 정함(rag_api 와 같음)
    pool = await asyncpg.create_pool(cfg.database_url, min_size=1, max_size=4, server_settings={"timezone": "Asia/Seoul"})
    try:
        await verify_pipeline_release(pool)
        # ponytail: 부서 표는 시작 때 한 번(서버와 같음). 부서를 더하거나 폐지하면 재시작
        rows = await pool.fetch("SELECT dept_code, is_active FROM department")
        app.state.cfg, app.state.active_pack = cfg, pack
        app.state.departments = {r["dept_code"]: r["is_active"] for r in rows}
        app.state.lookup_doc = ingestion.pg_lookup(pool)
        app.state.s3 = boto3.client("s3", endpoint_url=cfg.s3_endpoint_url)
        # 판 순서 · 판 지정 읽기가 버전 관리에 기댐(pipeline.md §2 시작할 때 확인). 꺼져 있으면 시작하지 않음
        versioning = app.state.s3.get_bucket_versioning(Bucket=cfg.raw_bucket).get("Status")
        if versioning != "Enabled":
            raise RuntimeError(f"원천 버킷 {cfg.raw_bucket} 의 버전 관리가 켜져 있지 않습니다(Status={versioning})")
        app.state.intake = ingestion.PgIntake(pool)  # 작업 · 접수 기록 · 작업 결과 + doc_upload (DB 계정 rag_pipeline)
        async with AsyncExitStack() as resources:
            app.state.app_session_client = None
            if auth_enabled:
                app.state.auth_public_origin = https_origin(cfg.auth_public_origin, "PIPE_AUTH_PUBLIC_ORIGIN")
                app.state.app_session_client = await resources.enter_async_context(
                    app_session_client(cfg.auth_app_origin, cfg.auth_ca_file))
            yield
    finally:
        await pool.close()


def create_app() -> FastAPI:
    app = FastAPI(title="rag_pipeline", lifespan=lifespan, max_body_size=64 * 1024)  # 업로드 라우트만 더 큼
    app.dependency_overrides[get_auth_context] = pipeline_auth_context
    app.include_router(ingestion.router)
    install_error_handlers(app, ingestion.trace_id)

    @app.get("/healthz", include_in_schema=False)
    async def health() -> dict[str, str]:
        # The server only starts accepting HTTP after the existing startup
        # checks for DB, tokenizer and the versioned object bucket.
        return {"status": "ok"}

    return app


app = create_app()
