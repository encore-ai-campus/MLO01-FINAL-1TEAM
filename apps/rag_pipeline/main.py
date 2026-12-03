"""파이프라인 앱 시작점(`uvicorn rag_pipeline.main:app`). 지금은 통합 적재 API 만.

시작할 때 한 번 준비해 `app.state` 에 둡니다: 설정, 활성 팩, 부서 표(입력 검사), DB 풀(기존 문서 조회 · 적재 큐), 원천 버킷 클라이언트, 접수 기록.
로그인 판정은 인증 모듈(보안 담당)이 `dependency_overrides[get_auth_context]` 로 끼웁니다. 끼우지 않으면 늘 비로그인이라 401.
실행 단위(서버와 같은 이미지의 다른 명령 / 별도 이미지)와 웹 앞단 경로는 인프라가 정합니다(인프라 요청서 2절 3번).
"""
import asyncio
import os
from contextlib import asynccontextmanager
from dataclasses import dataclass

import asyncpg
import boto3
from fastapi import FastAPI

from rag_pipeline import ingestion
from rag_shared import logs
from rag_shared.embed_tokens import KURE_V3_TOKENIZER_SHA256, load_verified_tokenizer
from rag_shared.errors import install_error_handlers
from rag_shared.limit_settings import request_limit
from rag_shared.rate_limits import create_limiter, watch_policy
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

    @classmethod
    def from_env(cls) -> "Config":
        e = os.environ.get
        return cls(os.environ["DATABASE_URL"], os.environ["ACTIVE_PACKS"], os.environ["RAW_BUCKET"],
                   e("S3_ENDPOINT_URL") or None, e("KMS_KEY_ID") or None,
                   e("EMBED_TOKENIZER_PATH", ""), e("EMBED_TOKENIZER_SHA256", KURE_V3_TOKENIZER_SHA256),
                   e("EMBED_BASE_URL", cls.embed_base_url), e("EMBED_MODEL", cls.embed_model), e("EMBED_API_KEY", cls.embed_api_key),
                   float(e("PIPELINE_EMBED_TIMEOUT_S", cls.embed_timeout_s)), int(e("WORKER_CONCURRENCY", cls.worker_concurrency)),
                   int(e("EMBED_SLOTS", cls.embed_slots)))


@asynccontextmanager
async def lifespan(app: FastAPI):
    logs.setup("rag_pipeline")
    cfg = Config.from_env()
    pack = active_pack(cfg.active_packs)  # 틀리면 DB 에 붙기 전에 멈춤
    load_verified_tokenizer(cfg.embed_tokenizer_path, cfg.embed_tokenizer_sha256)  # 없거나 판이 다르면 마찬가지로 멈춤(계약 3.4). 조각 처리를 붙일 때 이 값을 씀
    # DB 의 시간대 없는 TIMESTAMP 는 한국 시각(경계 계약 1.1). 설치의 DB 기본 시간대 설정이 빠져도 같게 연결에도 정함(rag_api 와 같음)
    pool = await asyncpg.create_pool(cfg.database_url, min_size=1, max_size=4, server_settings={"timezone": "Asia/Seoul"})
    refresh = None
    try:
        app.state.rate_limiter = await create_limiter(pool, publisher=False)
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
        if app.state.rate_limiter is not None:
            refresh = asyncio.create_task(watch_policy(app.state.rate_limiter))
        yield
    finally:
        if refresh is not None:
            refresh.cancel()
            await asyncio.gather(refresh, return_exceptions=True)
        await pool.close()


def create_app() -> FastAPI:
    app = FastAPI(title="rag_pipeline", lifespan=lifespan, max_body_size=request_limit("max_body_bytes"))  # 업로드 라우트만 더 큼
    app.include_router(ingestion.router)
    install_error_handlers(app, ingestion.trace_id)
    generate = app.openapi

    def openapi() -> dict:  # 조회 · SSE 는 경로 인자뿐이라 나올 수 없는 422 를 FastAPI 가 기본으로 적음 → 뺌
        schema = generate()
        for path in ingestion.JOB_PATHS:
            schema["paths"][path]["get"]["responses"].pop("422", None)
        models = schema["components"]["schemas"]
        models.pop("HTTPValidationError", None)
        models.pop("ValidationError", None)
        return schema
    app.openapi = openapi
    return app


app = create_app()
