"""Unit tests for index_dictionary, chunk_history_migrate, and archive title fallback."""
import asyncio
import hashlib
import random
import uuid
from datetime import UTC, date, datetime

import pytest

from storage_fakes import MemoryArchiveStore

from rag_api.auth.context import AuthContext
from rag_api.contracts.search import ArchiveSearchRequest
from rag_api.search import archive as archive_search
from rag_pipeline import chunk_history_migrate
from rag_pipeline.index_dictionary import APPLIED_DICT_VERSION_MAX, IndexDictionary, combined_version, version_index_inputs
from rag_pipeline.storage import archive_uri
from rag_shared.policy.document_view import viewer


def _rows(*versions: str) -> list[dict[str, str]]:
    return [{"dict_version": v} for v in versions]


def test_combined_version_preserves_short_sets_and_compacts_overflow_with_fingerprint():
    assert combined_version([]) == ""
    assert combined_version(_rows("v2.3", "v2.1", "v2.3")) == "v2.1,v2.3"

    # 팀 v2.4 DB 시드(v2.1, v2.3) + 팩 4종이 합쳐져 34자가 되는 실제 재현 사례
    versions = ("rv1", "rv2", "v-private", "v-test", "v2.1", "v2.3")
    full = ",".join(sorted(versions))
    assert len(full) == 34 > APPLIED_DICT_VERSION_MAX

    compacted = combined_version(_rows(*versions))
    expected_hash = hashlib.sha256(full.encode("utf-8")).hexdigest()[:8]
    assert len(compacted) <= APPLIED_DICT_VERSION_MAX
    assert compacted == f"+3,v-test,v2.1,v2.3#{expected_hash}"

    # 생략된 앞쪽 판 하나만 바뀌어도 해시가 달라져 태깅 판 추적이 유지됨
    changed = combined_version(_rows("rv1b", *versions[1:]))
    assert len(changed) <= APPLIED_DICT_VERSION_MAX
    assert changed != compacted and changed.startswith("+3,v-test,v2.1,v2.3#")

    # 32자 단일 판과 기존 판이 함께 있어도 32자 안에 들어감
    long_single = combined_version(_rows("v2.1", "v" * 32))
    assert len(long_single) <= APPLIED_DICT_VERSION_MAX
    assert long_single.startswith("+1,") and "#" in long_single

    # 개별 dict_version 자체가 32자를 넘으면 여전히 거부
    with pytest.raises(ValueError, match="applied_dict_version"):
        combined_version(_rows("v" * 33))


@pytest.mark.parametrize("head_title", [None, "", "   ", "\t\n", "\u3000", 123])
def test_version_index_inputs_falls_back_on_blank_or_whitespace_header_title(head_title):
    doc = {
        "title": "문서 기본 제목",
        "knowledge_pack": "base",
        "allowed_depts": ["ALL_EMP"],
        "security_level": "C",
    }
    title, acl = version_index_inputs({"title": head_title}, doc, pending=False)
    assert title == "문서 기본 제목"
    assert acl == ("base", ["ALL_EMP"], "C")


def test_version_index_inputs_keeps_nonempty_and_over_255_legacy_header_title():
    doc = {
        "title": "문서 기본 제목",
        "knowledge_pack": "base",
        "allowed_depts": ["ALL_EMP"],
        "security_level": "C",
    }
    long_title = "가" * 260
    assert version_index_inputs({"title": "판 고유 제목"}, doc)[0] == "판 고유 제목"
    assert version_index_inputs({"title": long_title}, doc)[0] == long_title


@pytest.mark.parametrize("raw_title", ["''", '"   "', '"\\t\\n"', '"\u3000"', "123"])
def test_chunk_history_migrate_prepare_chunks_skips_whitespace_or_invalid_title(raw_title):
    row = {
        "version_id": uuid.uuid4(),
        "doc_version": "v1.0",
        "raw_markdown": f"---\ndoc_id: MIG-001\ntitle: {raw_title}\n---\n# 본문\n내용\n",
        "pii_purged_at": None,
        "chunk_archive_uri": None,
        "chunk_archive_version_id": None,
        "chunk_archive_sha256": None,
    }
    with pytest.raises(chunk_history_migrate._SkipVersion) as exc:
        asyncio.run(chunk_history_migrate._prepare_chunks(
            "MIG-001", row, archive_store=None, tok=None, embed_max_tokens=512, dry_run=True,
        ))
    assert exc.value.reason == "missing_header"


def test_chunk_history_migrate_prepare_chunks_keeps_over_255_legacy_title_on_archive_path():
    vid = uuid.uuid4()
    long_title = "가" * 260
    row = {
        "version_id": vid,
        "doc_version": "v1.0",
        "raw_markdown": f"---\ndoc_id: MIG-001\ntitle: \"{long_title}\"\n---\n# 본문\n내용\n",
        "pii_purged_at": None,
        "chunk_archive_uri": archive_uri("archive-bkt", vid),
        "chunk_archive_version_id": "v-obj-1",
        "chunk_archive_sha256": "a" * 64,
    }
    source, head, chunks = asyncio.run(chunk_history_migrate._prepare_chunks(
        "MIG-001", row, archive_store=MemoryArchiveStore(bucket="archive-bkt"), tok=None, embed_max_tokens=512, dry_run=True,
    ))
    assert (source, head["title"], chunks) == ("archive", long_title, [])


def test_archive_chunk_hits_matches_version_index_inputs_title_fallback(monkeypatch):
    vid = uuid.uuid4()
    seen_titles: list[list[str]] = []
    monkeypatch.setattr(archive_search, "tokenize_ko", lambda text: text.split())

    class FakeCursor:
        def __init__(self, rows):
            self._rows = list(rows)

        async def fetch(self, n):
            out, self._rows = self._rows[:n], self._rows[n:]
            return out

    class FakeConn:
        async def cursor(self, sql, *args):
            return FakeCursor([{
                "version_id": vid,
                "doc_id": "ARC-001",
                "title": "휴가 기준",
                "doc_type": "official_policy",
                "doc_version": "v1.0",
                "version_status": "archived",
                "is_current": False,
                "effective_from": date(2025, 1, 1),
                "effective_to": date(2025, 12, 31),
                "security_level": "C",
                "best_chunk": "c-1",
            }])

        async def fetch(self, sql, *args):
            if "left(raw_markdown" in sql:
                return [(vid, '---\ndoc_id: ARC-001\ntitle: "   "\nallowed_depts: [ALL_EMP]\nsecurity_level: C\n---\n본문\n')]
            # CHUNK_CHECK_SQL: 마지막 배열 인자가 titles
            seen_titles.append(list(args[-1]))
            return [{"version_id": vid, "content": "본문 내용", "beyond_title": False}]

    ctx = AuthContext(
        principal_type="user", user_id=uuid.uuid4(), status="ACTIVE",
        dept_code="FIN", role="EMPLOYEE", extra_depts=[], active_pack="base", snapshot_at=datetime.now(UTC),
    )
    req = ArchiveSearchRequest(query="휴가", limit=5)
    hits = asyncio.run(archive_search.chunk_hits(
        FakeConn(), req, ctx, date(2026, 12, 9), ["휴가"], ["휴가"], viewer(ctx), 120,
    ))
    assert hits == []
    assert seen_titles == [["휴가 기준"]]


@pytest.mark.parametrize("seed", range(20))
def test_concepts_finds_every_term_wherever_its_words_stand_together(seed):
    pick = random.Random(seed)
    words = [pick.choice("가나다라마") for _ in range(pick.randrange(12))]
    terms = [[[pick.choice("가나다라마바") for _ in range(pick.randint(1, 3))] for _ in range(pick.randint(1, 3))] for _ in range(30)]
    row = {"knowledge_pack": "base", "allowed_depts": ["ALL_EMP"]}
    dictionary = IndexDictionary("v", tuple((row | {"concept_id": str(n)}, tuple(term)) for n, term in enumerate(terms)))
    text = f" {' '.join(words)} "
    expected = [str(n) for n, term in enumerate(terms) if any(f" {' '.join(p)} " in text for p in term)]
    assert dictionary.concepts(" ".join(words), "base", ["ALL_EMP"], "C") == expected
