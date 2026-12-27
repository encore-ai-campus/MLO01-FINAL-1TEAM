"""단위 시험 공통 준비."""
import os
from unittest.mock import AsyncMock

import pytest

from rag_shared import account_state
from rag_shared.embed_tokens import load_tokenizer


@pytest.fixture(autouse=True)
def _no_worker_metrics_port(monkeypatch):
    """`worker.main` 을 부르는 시험이 실제 포트를 열지 않게."""
    monkeypatch.setenv("WORKER_METRICS_PORT", "0")


@pytest.fixture
def open_accounts(monkeypatch):
    """DB 없는 앱에 승인된 사람으로 들어오는 시험: 그 계정이 있고 이용 종료일이 없음. 막히는 쪽은 통합 시험 `test_account_end_date.py`."""
    monkeypatch.setattr(account_state, "read_account", AsyncMock(return_value={"approved": True, "expired": False, "access_end_date": None, "granted_depts": []}))


@pytest.fixture(scope="session")
def kure():
    """KURE-v3 토크나이저(`EMBED_TOKENIZER_PATH`). 없으면 건너뜀. CI 는 고정 판을 받아 넣음(.github/workflows/rag-ci.yml)."""
    path = os.environ.get("EMBED_TOKENIZER_PATH")
    if not path:
        pytest.skip("EMBED_TOKENIZER_PATH 가 없음(토크나이저가 필요한 시험)")
    return load_tokenizer(path)
