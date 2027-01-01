"""공통 계약 시험을 이 컴퓨터만으로 되는 저장소에 돌림: 메모리 · 폴더 둘. S3 는 `tests/integration/test_storage_s3_everywhere.py`(실제 RustFS).

마운트한 공유 폴더에서도 같은 시험을 돌릴 수 있음: `RAG_TEST_FOLDER=<마운트한 빈 폴더>`.
"""
import os
from pathlib import Path
from uuid import uuid4

import pytest
from storage_contract import *  # noqa: F403
from storage_contract import Place
from storage_fakes import MemoryStorage, prepare_folder

from rag_pipeline.storage import FolderStorage, StorageAccessError, StorageRequestError, StorageTransientError


def _break_memory(storage: MemoryStorage, kind: str) -> None:
    error = {"access": StorageAccessError, "request": StorageRequestError, "transient": StorageTransientError}[kind]("x", cause_name="Made")
    storage.fail |= {"open": error, "find": error}


def open_folder(root: str, versioned: bool) -> FolderStorage:
    return FolderStorage(Path(root), "test", versioned=versioned)


def _break_folder(storage: FolderStorage, kind: str) -> None:
    if kind == "transient":  # 마운트가 풀림: 빈 폴더만 남음
        os.rename(storage.root, storage.root.with_name(storage.root.name + "-gone"))
        storage.root.mkdir()
    elif kind == "access":
        if os.geteuid() == 0:
            pytest.skip("root 는 권한을 보지 않음")
        (storage.root / "docs").chmod(0)
    else:
        docs = storage.root / "docs"
        docs.rename(docs.with_name("real"))
        docs.symlink_to(docs)  # 돌고 도는 이름


@pytest.fixture(params=["memory", "folder", "versioned folder"])
def place(request, tmp_path):
    if request.param == "memory":
        storage = MemoryStorage()
        yield Place(lambda: storage, processes=False, break_it=_break_memory, mark_deleted=MemoryStorage.mark_deleted if storage.supports("versions") else None)
        return
    root = prepare_folder(Path(os.environ.get("RAG_TEST_FOLDER", tmp_path)) / uuid4().hex, "test")
    open_folder(str(root), True).check()
    yield Place(open_folder, (str(root), request.param == "versioned folder"), break_it=_break_folder)
    if (root / "docs").exists() and not (root / "docs").is_symlink():
        (root / "docs").chmod(0o750)
