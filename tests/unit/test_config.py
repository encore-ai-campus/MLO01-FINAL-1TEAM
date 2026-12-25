from textwrap import dedent
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import yaml

from rag_api.shared.config import Config
from rag_shared.limit_settings import (
    AUDIT_REQUEST_FIELDS, CANDIDATE_PAGE_FIELDS, CONCEPT_REQUEST_FIELDS, DEFAULT_PATH, QA_HISTORY_REQUEST_FIELDS,
    SETTINGS_REQUEST_FIELDS,
    RequestLimits, request_limit, startup_settings,
)


def test_defaults_and_env():
    c = Config.from_env({"DATABASE_URL": "postgresql://x", "KEYWORD_TOP_K": "30", "EMBED_TIMEOUT_S": "1.5",
                         "VECTOR_CHANNEL_ENABLED": "False"})
    assert (c.keyword_top_k, c.embed_timeout_s, c.vector_channel_enabled) == (30, 1.5, False)
    assert (c.vector_top_k, c.rrf_k, c.result_top_n, c.ontology_expansion_enabled) == (20, 60, 20, False)
    assert "postgresql://x" not in repr(c) and "unused" not in repr(c)  # 비밀 값은 repr 에 안 나옴


def test_llm_values_default_and_env():
    c = Config(database_url="x")
    assert (c.llm_base_url, c.llm_model, c.llm_api_key, c.llm_timeout_s, c.llm_max_tokens, c.llm_temperature, c.llm_top_p,
            c.llm_reasoning_effort, c.llm_thinking, c.llm_max_concurrency, c.llm_slot_wait_s, c.qa_evidence_chunks,
            c.law_ef_search) == (
        "", "", "unused", 20.0, 4096, 0.0, 0.9, "none", "", 1, 2.0, 5, 200)  # 주소가 비면 LLM 을 부르지 않음
    c = Config.from_env({"DATABASE_URL": "x", "LLM_BASE_URL": "http://h/v1", "LLM_MODEL": "m", "LLM_API_KEY": "k-비밀",
                         "LLM_TIMEOUT_S": "5", "LLM_MAX_TOKENS": "100", "LLM_TEMPERATURE": "0.2",
                         "LLM_REASONING_EFFORT": "", "LLM_MAX_CONCURRENCY": "4", "LLM_SLOT_WAIT_S": "0.5", "LLM_TOP_P": "1"})
    assert c.llm_top_p == 1.0
    assert (c.llm_base_url, c.llm_model, c.llm_timeout_s, c.llm_max_tokens, c.llm_temperature, c.llm_reasoning_effort,
            c.llm_max_concurrency, c.llm_slot_wait_s) == ("http://h/v1", "m", 5.0, 100, 0.2, "", 4, 0.5)
    assert "k-비밀" not in repr(c)
    c = Config.from_env({"DATABASE_URL": "x", "LLM_SLOT_WAIT_S": "0", "LLM_TEMPERATURE": "0", "LLM_MAX_TOKENS": "1"})
    assert (c.llm_slot_wait_s, c.llm_temperature, c.llm_max_tokens) == (0, 0, 1)  # 경계값은 받음


def test_rule_and_app_values_default_to_current_and_read_env():
    c = Config(database_url="x")
    assert (c.insufficient_coverage_min, c.insufficient_cosine_min, c.insufficient_coverage_chunks,
            c.db_connect_timeout_s, c.db_pool_size, c.embed_warmup_timeout_s, c.rules_path) == (
        0.40, 0.21, 10, 5.0, 10, 3.0, "")
    names = ("INSUFFICIENT_COVERAGE_MIN", "INSUFFICIENT_COSINE_MIN", "INSUFFICIENT_COVERAGE_CHUNKS",
             "DB_CONNECT_TIMEOUT_S", "DB_POOL_SIZE", "EMBED_WARMUP_TIMEOUT_S", "RULES_PATH")
    values = ("0.5", "0.3", "5", "2.5", "4", "1.5", "/x/rules.yaml")
    c = Config.from_env({"DATABASE_URL": "x", **dict(zip(names, values))})
    assert (c.insufficient_coverage_min, c.insufficient_cosine_min, c.insufficient_coverage_chunks,
            c.db_connect_timeout_s, c.db_pool_size, c.embed_warmup_timeout_s, c.rules_path) == (
        0.5, 0.3, 5, 2.5, 4, 1.5, "/x/rules.yaml")
    c = Config.from_env({"DATABASE_URL": "x", "INSUFFICIENT_COVERAGE_MIN": "0", "INSUFFICIENT_COSINE_MIN": "1"})
    assert (c.insufficient_coverage_min, c.insufficient_cosine_min) == (0, 1)  # 경계값은 받음


@pytest.mark.parametrize("env", [
    {},                                                        # DATABASE_URL 없음
    {"DATABASE_URL": ""},                                       # 빈 DATABASE_URL 도 없음(로컬 기본 DB 로 붙지 않게)
    {"DATABASE_URL": "x", "VECTOR_CHANNEL_ENABLED": "yes"},    # bool 은 true/false 만
    {"DATABASE_URL": "x", "PROXIMITY_BOOST_ENABLED": "true"},  # 크기 값 없음
    {"DATABASE_URL": "x", "RERANK_ENABLED": "true"},           # 모델 없음
    *({"DATABASE_URL": "x", name: v} for name in ("INSUFFICIENT_COVERAGE_MIN", "INSUFFICIENT_COSINE_MIN",
                                                  "R3_EVIDENCE_UNION_MIN", "R3_EVIDENCE_SINGLE_MIN")
      for v in ("-0.01", "1.01", "nan", "inf")),               # 근거 부족 기준값은 0~1
    *({"DATABASE_URL": "x", "ONTOLOGY_EXPANSION_MODE": v} for v in ("", "weighted", "FLAT")),
    *({"DATABASE_URL": "x", "R3_MODE": v} for v in ("", "union", "LEGACY")),
    *({"DATABASE_URL": "x", "RRF_WEIGHT_EXPANSION": v} for v in ("0", "-0.1", "nan", "inf")),
    *({"DATABASE_URL": "x", "RRF_WEIGHT_RELATED_DOCS": v} for v in ("-0.1", "nan", "inf")),
    *({"DATABASE_URL": "x", name: v} for name in ("TERM_STATS_REFRESH_S", "ONTOLOGY_REFRESH_S") for v in ("0", "-1", "nan", "inf")),  # 갱신 주기도 0 보다 큰 유한값
    {"DATABASE_URL": "x", "LLM_BASE_URL": "http://h/v1"},                          # 주소가 있는데 모델이 없음
    {"DATABASE_URL": "x", "LLM_BASE_URL": "http://h/v1", "LLM_MODEL": "m", "LLM_MAX_CONCURRENCY": "0"},  # 슬롯 0
    *({"DATABASE_URL": "x", "LLM_TIMEOUT_S": v} for v in ("0", "-1", "nan", "inf")),   # 시간 상한은 0 보다 큰 유한값
    *({"DATABASE_URL": "x", "LLM_TOP_P": v} for v in ("0", "-0.1", "1.01", "nan", "inf")),  # top_p 는 0 초과 1 이하
    *({"DATABASE_URL": "x", name: v} for name in ("LLM_SLOT_WAIT_S", "LLM_TEMPERATURE")
      for v in ("-0.1", "-1", "nan", "inf")),                                         # 0 이상 유한값
    *({"DATABASE_URL": "x", name: v} for name in ("LLM_MAX_TOKENS", "LLM_MAX_CONCURRENCY", "EMBED_MAX_TOKENS",
                                                  "ONTOLOGY_EXPANSION_LIMIT", "LAW_EF_SEARCH")
      for v in ("0", "-1")),
    *({"DATABASE_URL": "x", "LLM_THINKING": v} for v in ("enabled", "on", "DISABLED")),
    {"DATABASE_URL": "x", "LLM_PROVIDER": "compatible", "LLM_BASE_URL": "http://127.0.0.1:8000/v1", "LLM_MODEL": "m",
     "LLM_THINKING": "disabled"},
    {"DATABASE_URL": "x", "LLM_PROVIDER": "openai", "LLM_MODEL": "gpt-5", "LLM_API_KEY": "sk-test",
     "LLM_THINKING": "disabled"},
    *({"DATABASE_URL": "x", name: v} for name in ("VERIFY_INTERVAL_MONTHS", "VERIFY_LONG_INTERVAL_MONTHS") for v in ("0", "-1")),  # 점검 주기 1개월 이상
    *({"DATABASE_URL": "x", "EXPIRY_NOTICE_DAYS": v} for v in ("0", "-1", "366", "abc")),  # 종료 예정 기준 1~365일
])
def test_rejected_at_start(env):
    with pytest.raises(ValueError):
        Config.from_env(env)


def test_verify_interval_defaults_and_env():
    """낡은 문서 배지의 점검 주기(경계 계약 4.11)와 종료 예정 기준 일수. 장은 쉼표로 여럿(공백 무시)."""
    c = Config(database_url="x")
    assert (c.verify_interval_months, c.verify_long_interval_months, c.verify_long_interval_chapters,
            c.long_interval_chapters, c.expiry_notice_days) == (6, 12, "ch01", ("ch01",), 30)
    c = Config.from_env({"DATABASE_URL": "x", "VERIFY_INTERVAL_MONTHS": "3", "VERIFY_LONG_INTERVAL_MONTHS": "1",
                         "VERIFY_LONG_INTERVAL_CHAPTERS": " ch01, ch02 ,,", "EXPIRY_NOTICE_DAYS": "45"})
    assert (c.verify_interval_months, c.verify_long_interval_months, c.long_interval_chapters,
            c.expiry_notice_days) == (3, 1, ("ch01", "ch02"), 45)
    assert Config.from_env({"DATABASE_URL": "x", "EXPIRY_NOTICE_DAYS": "1"}).expiry_notice_days == 1
    assert Config.from_env({"DATABASE_URL": "x", "EXPIRY_NOTICE_DAYS": "365"}).expiry_notice_days == 365
    assert Config(database_url="x", verify_long_interval_chapters="").long_interval_chapters == ()  # 비우면 긴 주기 없음


def test_p1a_expansion_and_r3_config_defaults_env_and_bool_rejection():
    c = Config(database_url="x")
    assert (c.ontology_expansion_mode, c.rrf_weight_expansion, c.rrf_weight_related_docs,
            c.r3_mode, c.r3_evidence_union_min, c.r3_evidence_single_min) == (
        "flat", 0.4, 0.25, "legacy", 0.50, 0.25
    )
    c2 = Config.from_env({
        "DATABASE_URL": "x",
        "ONTOLOGY_EXPANSION_MODE": "hierarchical",
        "RRF_WEIGHT_EXPANSION": "0.35",
        "RRF_WEIGHT_RELATED_DOCS": "0.0",
        "R3_MODE": "evidence_set",
        "R3_EVIDENCE_UNION_MIN": "0.60",
        "R3_EVIDENCE_SINGLE_MIN": "0.20",
    })
    assert (c2.ontology_expansion_mode, c2.rrf_weight_expansion, c2.rrf_weight_related_docs,
            c2.r3_mode, c2.r3_evidence_union_min, c2.r3_evidence_single_min) == (
        "hierarchical", 0.35, 0.0, "evidence_set", 0.60, 0.20
    )
    for field_name in ("rrf_weight_expansion", "rrf_weight_related_docs",
                       "r3_evidence_union_min", "r3_evidence_single_min"):
        with pytest.raises(ValueError):
            Config(database_url="x", **{field_name: True})


def test_qa_multiturn_config_defaults_env_and_validation():
    c = Config(database_url="x")
    assert (c.qa_rewrite_mode, c.qa_rewrite_timeout_s, c.qa_rewrite_max_tokens,
            c.qa_history_prompt_turns, c.qa_history_include_assistant) == ("always", 3.0, 128, 4, True)
    c2 = Config.from_env({
        "DATABASE_URL": "x",
        "LLM_TIMEOUT_S": "10",
        "QA_REWRITE_MODE": "heuristic",
        "QA_REWRITE_TIMEOUT_S": "2.5",
        "QA_REWRITE_MAX_TOKENS": "64",
        "QA_HISTORY_PROMPT_TURNS": "0",
        "QA_HISTORY_INCLUDE_ASSISTANT": "false",
    })
    assert (c2.qa_rewrite_mode, c2.qa_rewrite_timeout_s, c2.qa_rewrite_max_tokens,
            c2.qa_history_prompt_turns, c2.qa_history_include_assistant) == ("heuristic", 2.5, 64, 0, False)
    assert Config.from_env({"DATABASE_URL": "x", "QA_REWRITE_MODE": "off", "QA_REWRITE_MAX_TOKENS": "32"}).qa_rewrite_mode == "off"
    for bad in (
        {"qa_rewrite_mode": "auto"},
        {"qa_rewrite_mode": "ALWAYS"},
        {"qa_rewrite_timeout_s": 0.0},
        {"qa_rewrite_timeout_s": -1.0},
        {"qa_rewrite_timeout_s": float("nan")},
        {"qa_rewrite_timeout_s": float("inf")},
        {"qa_rewrite_timeout_s": True},
        {"llm_timeout_s": 2.0, "qa_rewrite_timeout_s": 3.0},
        {"qa_rewrite_max_tokens": 31},
        {"qa_rewrite_max_tokens": True},
        {"qa_history_prompt_turns": -1},
        {"qa_history_prompt_turns": True},
        {"qa_history_include_assistant": 1},
    ):
        with pytest.raises(ValueError):
            Config(database_url="x", **bad)


# --- 요청 입력 한도(서버 시작 때 읽음, D8) -------------------------------------------------------------------------

def test_request_limit_defaults_match_existing_contract():
    assert startup_settings().request.model_dump() == {
        "max_body_bytes": 65536, "upload_max_bytes": 2097152, "search_query_max_chars": 200,
        "search_dept_filter_max_items": 10, "dept_code_max_chars": 32, "search_doc_types_max_items": 4,
        "search_limit_default": 10, "search_limit_max": 30, "search_cursor_max_chars": 64,
        "archive_limit_default": 20, "archive_limit_max": 50,
        "qa_question_max_chars": 500, "qa_previous_query_max_chars": 500,
        "qa_history_max_turns": 6, "qa_history_item_max_chars": 500, "qa_doc_ids_max_items": 10,
        "doc_id_max_chars": 64, "doc_version_max_chars": 32, "chunk_id_max_chars": 128,
        "feedback_answer_max_chars": 8000, "feedback_comment_max_chars": 1000, "feedback_cited_chunk_ids_max_items": 20,
        "feedback_review_limit_default": 50, "feedback_review_limit_max": 200,
        "ojt_dept_questions_max": 10, "ojt_public_questions_min": 3, "ojt_public_questions_max": 5,
        "ojt_question_max_chars": 500, "reason_max_chars": 200,
        "audit_limit_default": 100, "audit_limit_max": 500, "audit_range_max_days": 366, "audit_export_max_rows": 100000,
        "concept_term_max_chars": 128, "concept_synonyms_max_items": 50, "concept_description_max_chars": 2000,
        "concept_query_max_chars": 100, "concept_candidate_limit_default": 50, "concept_candidate_limit_max": 200}


def limits_env(tmp_path, **limits):
    data = yaml.safe_load(DEFAULT_PATH.read_bytes())
    data["request"].update(limits)
    path = tmp_path / "limits.yaml"
    path.write_text(yaml.safe_dump(data))
    return {**os.environ, "PYTHONPATH": str(Path(__file__).parents[2] / "apps"), "RAG_API_LIMITS_FILE": str(path)}


@pytest.mark.parametrize("name", RequestLimits.model_fields)
def test_legacy_request_limit_names_are_rejected_even_when_empty(monkeypatch, name):
    monkeypatch.setenv(name.upper(), "")
    startup_settings.cache_clear()
    try:
        with pytest.raises(ValueError, match=name.upper()):
            request_limit(name)
    finally:
        startup_settings.cache_clear()


@pytest.mark.parametrize("limits", [{"qa_question_max_chars": 0}, {"doc_id_max_chars": -1},
                                    {"search_limit_default": 31}, {"upload_max_bytes": "2.5"},
                                    {"archive_limit_default": 51}, {"archive_limit_default": None},
                                    {"feedback_review_limit_default": 201}, {"feedback_review_limit_max": None}])
def test_invalid_request_limit_file_stops_import(tmp_path, limits):
    result = subprocess.run([sys.executable, "-B", "-c", "import rag_pipeline.main"], env=limits_env(tmp_path, **limits),
                            capture_output=True, text=True)
    assert result.returncode == 1 and next(iter(limits)) in result.stderr


@pytest.mark.parametrize("nest, fragment", [("root", "version: 5\n"), ("nested", "  enabled: true\n")])
def test_duplicate_yaml_key_stops_app_import(tmp_path, nest, fragment):
    env = limits_env(tmp_path)
    path = Path(env["RAG_API_LIMITS_FILE"])
    original = path.read_text()
    edited = original + fragment if nest == "root" else original.replace("  enabled: false\n", "  enabled: false\n" + fragment)
    path.write_text(edited)
    result = subprocess.run([sys.executable, "-B", "-c", "import rag_pipeline.main"], env=env,
                            capture_output=True, text=True)
    assert result.returncode == 1 and "duplicate mapping key" in result.stderr


def test_document_worker_starts_without_http_limits_file(tmp_path):
    env = limits_env(tmp_path)
    Path(env["RAG_API_LIMITS_FILE"]).unlink()
    env.update(DATABASE_URL="postgresql://fixture", ACTIVE_PACKS="base,it_service", RAW_BUCKET="raw",
               WORKER_CONCURRENCY="1", EMBED_TOKENIZER_PATH="tokenizer-fixture")
    code = dedent("""
        import asyncio
        import sys
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from rag_pipeline import worker

        store = SimpleNamespace(check=lambda: None, close=lambda: None)
        with (patch("rag_shared.embed_tokens.load_verified_tokenizer"),
              patch.object(worker, "build_original_store", return_value=store),
              patch.object(worker, "build_archive_store", return_value=None),
              patch.object(worker.asyncpg, "create_pool", new_callable=AsyncMock) as connect,
              patch.object(worker, "Worker") as task):
            connect.return_value.close = AsyncMock()
            task.return_value.loop = AsyncMock()
            asyncio.run(worker.main())
            assert connect.await_args.args == ("postgresql://fixture",)
            task.return_value.loop.assert_awaited_once()
            connect.return_value.close.assert_awaited_once()
        assert not {"rag_pipeline.main", "rag_pipeline.ingestion", "rag_shared.limit_settings"} & sys.modules.keys()
    """)
    result = subprocess.run([sys.executable, "-B", "-c", code], env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    for module in ("rag_api.main", "rag_pipeline.main"):
        result = subprocess.run([sys.executable, "-B", "-c", f"import {module}"], env=env,
                                capture_output=True, text=True)
        assert result.returncode == 1 and "FileNotFoundError" in result.stderr


_BODY_LIMIT_PROBE = dedent("""
    import asyncio
    import json
    from datetime import UTC, datetime

    import httpx

    from rag_api.main import create_app as create_api
    from rag_pipeline.ingestion import MAX_UPLOAD_BYTES
    from rag_pipeline.main import create_app as create_pipeline
    from rag_shared.auth_context import AuthContext, get_auth_context

    async def run():
        api = create_api()
        api.state.active_pack = "it_service"
        api_transport = httpx.ASGITransport(app=api, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=api_transport, base_url="http://test") as client:
            path = "/api/v1/search/documents"
            short = await client.post(path, json={"query": ""})
            content = b'{"query": ""}' + b" " * 2048
            large = await client.post(path, content=content, headers={"Content-Type": "application/json"})

        pipeline = create_pipeline()
        async def uploader():
            return AuthContext(principal_type="user", status="ACTIVE", role="ADMIN", active_pack="it_service",
                               snapshot_at=datetime.now(UTC))

        pipeline.dependency_overrides[get_auth_context] = uploader
        pipeline_transport = httpx.ASGITransport(app=pipeline, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=pipeline_transport, base_url="http://test") as client:
            path = "/admin/v1/ingestion/uploads"
            upload = await client.post(path, data={"mode": "new"}, files={"file": ("wrong.txt", b"x" * 5000)})
        print(json.dumps([short.status_code, large.status_code, upload.status_code, MAX_UPLOAD_BYTES]))

    asyncio.run(run())
""")


@pytest.mark.parametrize("upload_limit, upload_status", [(2097152, 422), (4096, 413)])
def test_body_limits_from_yaml_reach_both_http_routes(tmp_path, upload_limit, upload_status):
    env = limits_env(tmp_path, max_body_bytes=1024, upload_max_bytes=upload_limit)
    result = subprocess.run([sys.executable, "-B", "-c", _BODY_LIMIT_PROBE], env=env, capture_output=True, text=True, check=True)
    assert json.loads(result.stdout) == [422, 413, upload_status, upload_limit]


@pytest.mark.parametrize("configured, expected", [(None, 1024), ("768", 768)])
def test_pipeline_passes_the_same_token_limit_to_workers_and_embedding(configured, expected, monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock, Mock

    from rag_pipeline import worker
    from rag_shared import embed_tokens

    monkeypatch.setenv("DATABASE_URL", "postgresql://unused")
    monkeypatch.setenv("ACTIVE_PACKS", "base")
    monkeypatch.setenv("RAW_BUCKET", "test")
    monkeypatch.setenv("WORKER_CONCURRENCY", "2")
    if configured is None:
        monkeypatch.delenv("EMBED_MAX_TOKENS", raising=False)
    else:
        monkeypatch.setenv("EMBED_MAX_TOKENS", configured)

    pool, tok = AsyncMock(), object()
    monkeypatch.setattr(worker.logs, "setup", Mock())
    monkeypatch.setattr(embed_tokens, "load_verified_tokenizer", Mock(return_value=tok))
    monkeypatch.setattr(worker.asyncpg, "create_pool", AsyncMock(return_value=pool))
    from storage_fakes import MemoryOriginalStore
    monkeypatch.setattr(worker, "build_original_store", lambda *args, **kwargs: MemoryOriginalStore())
    monkeypatch.setattr(worker, "build_archive_store", lambda *args, **kwargs: None)
    client = Mock()
    monkeypatch.setattr(worker, "OpenAIEmbeddingClient", client)

    received = []

    async def loop(self, dsn, stop):
        assert self.pool is pool and self.tok is tok and self.embedder is client.return_value
        received.append(self.embed_max_tokens)

    monkeypatch.setattr(worker.Worker, "loop", loop)
    asyncio.run(worker.main())
    assert client.call_args.kwargs == {"tokenizer": tok, "max_tokens": expected}
    assert received == [expected, expected]
    pool.close.assert_awaited_once()


@pytest.mark.parametrize("invalid", ["0", "-1"])
def test_pipeline_rejects_nonpositive_embedding_limits(invalid, monkeypatch):
    from rag_pipeline.config import Config as PipelineConfig

    for name, value in {"DATABASE_URL": "unused", "ACTIVE_PACKS": "base", "RAW_BUCKET": "test",
                        "EMBED_MAX_TOKENS": invalid}.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(ValueError, match="EMBED_MAX_TOKENS"):
        PipelineConfig.from_env()


def test_config_graph_budget_defaults_match_graph_budget():
    """운영은 Config 값, 직접 생성(시험 · 도구 · MAX_GRAPH_HOPS)은 GraphBudget 기본값을 씀: 한쪽만 바꾸면 여기서 걸림."""
    from rag_api.knowledge_engine.types import GraphBudget

    assert Config(database_url="x").graph_budget == GraphBudget()


@pytest.mark.parametrize("backend", ["pg", "age"])
def test_law_ef_search_reaches_pg_search_builder(backend):
    from rag_api.knowledge_engine.pg_backend import build_pg_search, build_search

    cfg = Config.from_env({"DATABASE_URL": "postgresql://x", "LAW_EF_SEARCH": "120", "GRAPH_BACKEND": backend})
    assert cfg.law_ef_search == 120
    assert build_pg_search(object(), object(), cfg).laws.ef_search == 120
    assert build_search(object(), object(), cfg).laws.ef_search == 120  # AGE 갈래도 같은 PG 조립을 씀


def test_pipeline_operational_constants_env_and_validation(monkeypatch):
    from rag_pipeline.config import Config as PipelineConfig

    base = {"DATABASE_URL": "postgresql://unused", "RAW_BUCKET": "raw"}
    for key in (
        "PIPE_DB_POOL_MIN_SIZE", "PIPE_DB_POOL_MAX_SIZE", "PIPE_S3_CONNECT_TIMEOUT_S", "PIPE_S3_READ_TIMEOUT_S",
        "PIPE_S3_IO_TIMEOUT_S", "PIPE_ARCHIVE_IO_TIMEOUT_S", "PIPE_AUTH_TIMEOUT_S", "WORKER_POLL_S",
        "WORKER_PLAN_RETRIES", "WORKER_RETRY_DELAYS_S", "EMBED_BATCH_SIZE", "RECONCILE_PERIOD_S",
        "RECONCILE_STALE_MINUTES", "PIPE_SSE_POLL_S",
    ):
        monkeypatch.delenv(key, raising=False)
    for k, v in base.items():
        monkeypatch.setenv(k, v)
    defaults = PipelineConfig.from_env()
    assert (
        defaults.db_pool_min_size, defaults.db_pool_max_size, defaults.s3_connect_timeout_s, defaults.s3_read_timeout_s,
        defaults.s3_io_timeout_s, defaults.archive_io_timeout_s, defaults.auth_timeout_s, defaults.worker_poll_s,
        defaults.worker_plan_retries, defaults.worker_retry_delays_s, defaults.embed_batch_size,
        defaults.reconcile_period_s, defaults.reconcile_stale_minutes, defaults.sse_poll_s,
    ) == (1, 4, 5.0, 15.0, 30.0, 10.0, 3.0, 1.0, 3, (10, 60, 300), 32, 300.0, 10, 1.0)

    overrides = {
        "PIPE_DB_POOL_MIN_SIZE": "2",
        "PIPE_DB_POOL_MAX_SIZE": "6",
        "PIPE_S3_CONNECT_TIMEOUT_S": "4.5",
        "PIPE_S3_READ_TIMEOUT_S": "20.0",
        "PIPE_S3_IO_TIMEOUT_S": "45.0",
        "PIPE_ARCHIVE_IO_TIMEOUT_S": "12.5",
        "PIPE_AUTH_TIMEOUT_S": "2.5",
        "WORKER_POLL_S": "0.5",
        "WORKER_PLAN_RETRIES": "5",
        "WORKER_RETRY_DELAYS_S": "5, 15, 45",
        "EMBED_BATCH_SIZE": "16",
        "RECONCILE_PERIOD_S": "120.0",
        "RECONCILE_STALE_MINUTES": "15",
        "PIPE_SSE_POLL_S": "0.25",
    }
    for k, v in overrides.items():
        monkeypatch.setenv(k, v)
    custom = PipelineConfig.from_env()
    assert (
        custom.db_pool_min_size, custom.db_pool_max_size, custom.s3_connect_timeout_s, custom.s3_read_timeout_s,
        custom.s3_io_timeout_s, custom.archive_io_timeout_s, custom.auth_timeout_s, custom.worker_poll_s,
        custom.worker_plan_retries, custom.worker_retry_delays_s, custom.embed_batch_size,
        custom.reconcile_period_s, custom.reconcile_stale_minutes, custom.sse_poll_s,
    ) == (2, 6, 4.5, 20.0, 45.0, 12.5, 2.5, 0.5, 5, (5, 15, 45), 16, 120.0, 15, 0.25)

    for bad_env in (
        {"PIPE_DB_POOL_MIN_SIZE": "8", "PIPE_DB_POOL_MAX_SIZE": "4"},
        {"WORKER_RETRY_DELAYS_S": ""},
        {"WORKER_RETRY_DELAYS_S": "10,0"},
        {"WORKER_RETRY_DELAYS_S": "10,abc"},
        {"RECONCILE_STALE_MINUTES": "0"},
        {"EMBED_BATCH_SIZE": "0"},
        {"PIPE_S3_CONNECT_TIMEOUT_S": "0"},
        {"PIPE_SSE_POLL_S": "nan"},
    ):
        for k, v in {**overrides, **bad_env}.items():
            monkeypatch.setenv(k, v)
        with pytest.raises(ValueError):
            PipelineConfig.from_env()


def test_pack_cli_operational_constants_and_env_overrides(monkeypatch):
    from rag_pipeline import pack_ontology, pack_store
    from rag_pipeline.pack_database import InstallError

    assert (pack_store.DEFAULT_PACK_EMBED_TIMEOUT_S, pack_store.DEFAULT_PACK_DB_TIMEOUT_S) == (30.0, 5.0)
    assert (pack_ontology.DEFAULT_ONTOLOGY_BATCH_SIZE, pack_ontology.DEFAULT_VERSION_PREFETCH) == (256, 64)
    for key in ("RAG_PACK_EMBED_TIMEOUT_S", "RAG_PACK_DB_TIMEOUT_S", "RAG_PACK_ONTOLOGY_BATCH_SIZE"):
        monkeypatch.delenv(key, raising=False)
    assert pack_store._positive_float_env("RAG_PACK_EMBED_TIMEOUT_S", pack_store.DEFAULT_PACK_EMBED_TIMEOUT_S) == 30.0
    assert pack_store._positive_float_env("RAG_PACK_DB_TIMEOUT_S", pack_store.DEFAULT_PACK_DB_TIMEOUT_S) == 5.0
    assert pack_ontology._ontology_batch_size() == 256

    monkeypatch.setenv("RAG_PACK_EMBED_TIMEOUT_S", "45.5")
    monkeypatch.setenv("RAG_PACK_DB_TIMEOUT_S", "8.0")
    monkeypatch.setenv("RAG_PACK_ONTOLOGY_BATCH_SIZE", "128")
    assert pack_store._positive_float_env("RAG_PACK_EMBED_TIMEOUT_S", pack_store.DEFAULT_PACK_EMBED_TIMEOUT_S) == 45.5
    assert pack_store._positive_float_env("RAG_PACK_DB_TIMEOUT_S", pack_store.DEFAULT_PACK_DB_TIMEOUT_S) == 8.0
    assert pack_ontology._ontology_batch_size() == 128

    for bad in ("0", "-1", "nan", "inf", "abc"):
        monkeypatch.setenv("RAG_PACK_DB_TIMEOUT_S", bad)
        with pytest.raises(InstallError, match="RAG_PACK_DB_TIMEOUT_S"):
            pack_store._positive_float_env("RAG_PACK_DB_TIMEOUT_S", pack_store.DEFAULT_PACK_DB_TIMEOUT_S)
    for bad in ("0", "-5", "abc"):
        monkeypatch.setenv("RAG_PACK_ONTOLOGY_BATCH_SIZE", bad)
        with pytest.raises(InstallError, match="RAG_PACK_ONTOLOGY_BATCH_SIZE"):
            pack_ontology._ontology_batch_size()
