"""묶음 5 사전 감사 수정 회귀 시험(묶음 6과 겹치지 않는 전용 파일)."""
import asyncio
import json
import threading

from types import SimpleNamespace
from uuid import UUID

import pytest

import train_model
from rag_api.qa import shadow, trail_store
from rag_pipeline.jobs.training import group_numbers
from rag_pipeline.offboarding.values import Finder
from rag_pipeline.storage.folder import FolderStorage
from rag_pipeline.storage.ports import NO_VERSION, StorageError, StoredVersion
from rag_pipeline.swap_gate import Model, SwapRecord
from rag_shared.concept_candidates import CandidateScope, still_for_the_same_people
from rag_shared.tokenize import load_dictionary


def test_still_for_the_same_people_blocks_doc_type_change():
    scope = CandidateScope(
        status=None, security_level="B", allowed_depts=["HR"],
        source_doc_id="DOC-1", source_security_level="B", source_allowed_depts=["HR"],
        source_doc_type="ojt_guide",
    )
    assert still_for_the_same_people({"security_level": "B", "allowed_depts": ["HR"], "doc_type": "ojt_guide"}, scope)
    assert not still_for_the_same_people({"security_level": "B", "allowed_depts": ["HR"], "doc_type": "official_policy"}, scope)
    legacy = scope.model_copy(update={"source_doc_type": None})
    assert still_for_the_same_people({"security_level": "B", "allowed_depts": ["HR"], "doc_type": "official_policy"}, legacy)


def test_offboarding_redacts_chapter_id_frontmatter():
    finder = Finder(["emp12345678@corp.example", "12345678"])
    raw = (
        "---\n"
        "doc_id: IT-HR-001\n"
        "title: 안내\n"
        "chapter_id: emp12345678@corp.example\n"
        "---\n"
        "본문 내용입니다.\n"
    )
    assert finder.values(raw)
    redacted = finder.redact_version(raw)
    assert "emp12345678@corp.example" not in redacted
    assert not finder.values(redacted)


def test_folder_storage_deletable_blocks_symlink_parent_for_unversioned(tmp_path):
    store_root = tmp_path / "store"
    outside = tmp_path / "outside"
    store_root.mkdir()
    outside.mkdir()
    victim = outside / "keep.txt"
    victim.write_text("do not delete", encoding="utf-8")
    (store_root / ".rag-store").write_text("lineage\n", encoding="utf-8")
    (store_root / ".staging").mkdir()
    storage = FolderStorage(store_root, "lineage", versioned=False)
    storage.check()
    (store_root / "escape").symlink_to(outside)

    with pytest.raises(StorageError):
        storage.delete([StoredVersion("escape/keep.txt", NO_VERSION, 13, None)])
    assert victim.exists()


def test_swap_record_is_over_when_restored_before_backup():
    m = Model("m1", "a" * 64, "b" * 64, 512)
    rec = SwapRecord(swap_id="s1", status="restored", old=m, new=m, current="old", taken_at=None)
    assert rec.is_over is True


def test_training_group_numbers_keeps_empty_token_questions_separate():
    load_dictionary([], "v1.0")
    groups = group_numbers(["어떻게 해요?", "언제까지인가요?"])
    assert groups[0] != groups[1]


def test_train_model_refuse_text_blocks_secret_keys_and_exits_cleanly(tmp_path):
    with pytest.raises(train_model.Refused):
        train_model.refuse_text({"params": {"trainer.api_key": "abc"}})
    data_file = tmp_path / "train.jsonl"
    data_file.write_text('{"group": 0}\n', encoding="utf-8")
    sha = train_model.file_sha256(data_file)
    bad_manifest = tmp_path / "manifest.json"
    bad_manifest.write_text(json.dumps({
        "slot": "ranking",
        "file": "train.jsonl",
        "sha256": sha,
        "grade_a": 0,
        "trained_with": {"embed_model": "m"},
        "versions": {"code": "0" * 16},
        "note": "띄어쓰기가 있는 원문 글",
    }, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(SystemExit, match="글이나 주소"):
        train_model.read_data(bad_manifest)


def test_trail_store_save_runs_shadow_measure_in_worker_thread_before_write_now(monkeypatch):
    main_tid = threading.get_ident()
    events = []

    def fake_measure(_trail, _ranker, _evidence):
        events.append(("shadow", threading.get_ident() != main_tid))

    async def fake_write_now(_pool, _action, _trace_id, _write):
        events.append("write_now")
        return True

    monkeypatch.setattr(shadow, "measure", fake_measure)
    monkeypatch.setattr(trail_store, "write_now", fake_write_now)
    state = SimpleNamespace(pool=object(), versions={})
    trail = SimpleNamespace(response={"ok": True}, sent=False, trace_id="qa-1")
    asked = trail_store.Asked(
        user_id=UUID(int=1), ip=None, mode="all",
        snapshot=SimpleNamespace(answer_evidence=object()), shadow=object(),
    )
    ok = asyncio.run(trail_store.save(state, trail, asked))
    assert ok is True
    assert events == [("shadow", True), "write_now"]
