"""PIPE 기동 때 이미지 선언과 설정의 DB 계약 대조(verify_pipeline_release) — DB 에 닿기 전 갈래."""
import asyncio

import pytest

from rag_shared.db_contract_v24 import verify_pipeline_release

KEYS = ("RAG_DB_CONTRACT", "PIPE_IMAGE_DB_CONTRACT", "PIPE_IMAGE_DB_FEATURES")


@pytest.fixture
def env(monkeypatch):
    for key in KEYS:
        monkeypatch.delenv(key, raising=False)
    return monkeypatch


def test_nothing_declared_skips_the_check(env):
    assert asyncio.run(verify_pipeline_release(None)) is None


@pytest.mark.parametrize("values", [
    {"RAG_DB_CONTRACT": "v2.4"},
    {"PIPE_IMAGE_DB_CONTRACT": "v2.4"},
    {"PIPE_IMAGE_DB_FEATURES": "pipe-guards"},
    {"RAG_DB_CONTRACT": "v2.3", "PIPE_IMAGE_DB_CONTRACT": "v2.4"},
], ids=["config-only", "image-only", "features-only", "other-config"])
def test_partial_declaration_is_rejected_before_db(env, values):
    for key, value in values.items():
        env.setenv(key, value)
    with pytest.raises(RuntimeError, match="PIPE image and configured database contract differ"):
        asyncio.run(verify_pipeline_release(None))
