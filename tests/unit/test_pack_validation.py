"""팩 · 시드 공용 검사(rag_shared.pack_validation)의 거절 갈래 문구."""
import pytest

from rag_shared.embedding import embed_text
from rag_shared.pack_validation import checked_embed_text

CHUNK = {"chunk_id": "D-1::v1.0::c001", "section_path": "1장 > 1조", "content": "본문"}


def _chunk(**kw):
    chunk = {**CHUNK, **kw}
    chunk["embed_text"] = embed_text("제목", "ch01", "총칙", chunk["section_path"], chunk["content"])
    return chunk


def test_matching_embed_text_is_returned():
    chunk = _chunk()
    assert checked_embed_text(chunk, "제목", ("ch01", "총칙"), "chunk_id") == chunk["embed_text"]


@pytest.mark.parametrize("title, kw", [
    (None, {}),
    ("제목", {"section_path": None}),
    ("제목", {"content": "  \n"}),
], ids=["title", "section", "blank-content"])
def test_non_text_title_section_or_blank_content_is_rejected(title, kw):
    chunk = {**CHUNK, "embed_text": "", **kw}
    with pytest.raises(ValueError, match="D-1::v1.0::c001: 청크 제목·절 경로는 문자열이고 본문 문자열은 비어 있으면 안 됩니다"):
        checked_embed_text(chunk, title, ("ch01", "총칙"), "chunk_id")


def test_other_chapter_differs_from_file_embed_text():
    with pytest.raises(ValueError, match="만든 입력이 파일 embed_text 와 다름"):
        checked_embed_text(_chunk(), "제목", ("ch02", "총칙"), "chunk_id")
