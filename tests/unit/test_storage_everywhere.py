"""공통 계약 시험을 이 컴퓨터만으로 되는 저장소에 돌림. S3 는 `tests/integration/test_storage_s3_everywhere.py`(실제 RustFS)."""
import pytest
from storage_contract import *  # noqa: F403
from storage_contract import Place
from storage_fakes import MemoryStorage

from rag_pipeline.storage import StorageAccessError, StorageRequestError, StorageTransientError


def _break_memory(storage: MemoryStorage, kind: str) -> None:
    error = {"access": StorageAccessError, "request": StorageRequestError, "transient": StorageTransientError}[kind]("x", cause_name="Made")
    storage.fail |= {"open": error, "find": error}


@pytest.fixture(params=["memory"])
def place() -> Place:
    storage = MemoryStorage()
    return Place(lambda: storage, processes=False, break_it=_break_memory)
