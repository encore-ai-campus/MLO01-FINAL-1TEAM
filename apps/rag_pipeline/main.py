"""파이프라인 앱 시작점(`uvicorn rag_pipeline.main:app`). 지금은 통합 적재 API 만.

시작할 때 한 번 준비해 `app.state` 에 둡니다: 설정, 활성 팩, 부서 표(입력 검사), DB 풀(기존 문서 조회), 원천 버킷 클라이언트, 접수 기록.
로그인 판정은 인증 모듈(보안 담당)이 `dependency_overrides[get_auth_context]` 로 끼웁니다. 끼우지 않으면 늘 비로그인이라 401.
실행 단위(서버와 같은 이미지의 다른 명령 / 별도 이미지)와 웹 앞단 경로는 인프라가 정합니다(인프라 요청서 2절 3번).
"""
import os
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass

import asyncpg
import boto3
from fastapi import FastAPI, Request

from rag_pipeline import ingestion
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

    @classmethod
    def from_env(cls) -> "Config":
        return cls(os.environ["DATABASE_URL"], os.environ["ACTIVE_PACKS"], os.environ["RAW_BUCKET"],
                   os.environ.get("S3_ENDPOINT_URL") or None, os.environ.get("KMS_KEY_ID") or None)


def trace_id(request: Request) -> str:
    """요청마다 하나. 관리 기능과 같은 `adm-` 접두사(약속서 00 의 접두사 규칙, `/admin/v1`)."""
    if not hasattr(request.state, "trace_id"):
        request.state.trace_id = f"adm-{uuid.uuid4().hex}"
    return request.state.trace_id


@asynccontextmanager
async def lifespan(app: FastAPI):
    cfg = Config.from_env()
    pack = active_pack(cfg.active_packs)  # 틀리면 DB 에 붙기 전에 멈춤
    # DB 의 시간대 없는 TIMESTAMP 는 한국 시각(경계 계약 1.1). 설치의 DB 기본 시간대 설정이 빠져도 같게 연결에도 정함(rag_api 와 같음)
    pool = await asyncpg.create_pool(cfg.database_url, min_size=1, max_size=4, server_settings={"timezone": "Asia/Seoul"})
    try:
        # ponytail: 부서 표는 시작 때 한 번(서버와 같음). 부서를 더하거나 폐지하면 재시작
        rows = await pool.fetch("SELECT dept_code, is_active FROM departments")
        app.state.cfg, app.state.active_pack = cfg, pack
        app.state.departments = {r["dept_code"]: r["is_active"] for r in rows}
        app.state.lookup_doc = ingestion.pg_lookup(pool)
        app.state.s3 = boto3.client("s3", endpoint_url=cfg.s3_endpoint_url)
        app.state.intake = ingestion.MemoryIntake()
        yield
    finally:
        await pool.close()


def create_app() -> FastAPI:
    app = FastAPI(title="rag_pipeline", lifespan=lifespan, max_body_size=64 * 1024)  # 업로드 라우트만 더 큼
    app.include_router(ingestion.router)
    install_error_handlers(app, trace_id)
    return app


app = create_app()
