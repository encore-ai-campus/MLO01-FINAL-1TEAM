"""공유 청킹 함수(경계 계약 5.3). 합성 원문으로 경계 사례를 봅니다. 길이는 글자 수 그대로 맞춰 경계 한 글자 차이를 가립니다.
마지막 시험은 메인기획 정제 원문·조각 파일이 있을 때만 돕니다(환경 변수, 없으면 건너뜀. CI 는 건너뜀)."""
import hashlib
import json
import os
import random
import re
from pathlib import Path

import pytest
import yaml
from fakes import SIZES, cut_by

from rag_shared.chunking import ChunkTokenLimitExceeded, TooManyChunks, _fit_cut, chunk_markdown, version_chunks
from rag_shared.chunk_split import (
    _sections,
    _split_paragraph,
    _split_table,
    split_block as _split_block,
    split_tokens as _split_tokens,
)
from rag_shared.embed_tokens import count_embed_tokens
from rag_shared.embedding import embed_text
from rag_shared.version_header import render_header

TOK = None
META = {"doc_id": "T-DOC-001", "title": "시험 규정", "doc_version": "v1.0", "chapter_id": "ch01", "chapter_name": "시험 장"}


@pytest.fixture(autouse=True)
def _tok(kure):
    global TOK
    TOK = kure


def chunks(body: str, **meta):
    return chunk_markdown({**META, **meta}, body, cut_by(TOK))


def lens(cs):
    return [len(c.content) for c in cs]


def doc(*units: str, chapter: str = "장") -> str:
    """한 장 안의 조항들. 조항 i 의 본문은 units[i]."""
    return f"## {chapter}\n" + "\n".join(f"### 조{i}\n{u}" for i, u in enumerate(units))


def table(rows: int, row_len: int) -> str:
    """머리 2줄(11자) + 같은 길이 행. 전체 길이 = 11 + rows * (row_len + 1)."""
    return "\n".join(["| a |", "|---|", *("| " + "가" * (row_len - 4) + " |" for _ in range(rows))])


def test_chapters_and_clauses_keep_original_titles_and_ids():
    cs = chunks("# 문서 제목\n\n## 제1장 총칙\n\n### 제1조 (목적)\n\n" + "가" * 300 + "\n\n### 제2조 (정의)\n" + "나" * 300
                + "\n## 제2장 정산\n### 제3조 (기한)\n" + "다" * 300)
    assert [c.section_path for c in cs] == ["제1장 총칙 > 제1조 (목적)", "제1장 총칙 > 제2조 (정의)", "제2장 정산 > 제3조 (기한)"]
    assert [c.chunk_id for c in cs] == [f"T-DOC-001::v1.0::c00{i}" for i in (1, 2, 3)]
    assert [c.content for c in cs] == ["가" * 300, "나" * 300, "다" * 300]  # 제목 줄은 빠지고 본문만
    assert cs[0].embed_text == f"[시험 규정 | ch01 시험 장 | 제1장 총칙 > 제1조 (목적)]\n{'가' * 300}"


def test_paths_without_chapter_or_clause_and_headings_that_are_not_split_points():
    cs = chunks("앞 글 " + "가" * 300 + "\n### 조항만\n" + "나" * 300 + "\n## 장만\n" + "다" * 300 + "\n#### 소제목\n##붙은 제목\n" + "라" * 10)
    assert [c.section_path for c in cs] == ["본문", "조항만", "장만"]
    assert cs[2].content == "다" * 300 + "\n#### 소제목\n##붙은 제목\n" + "라" * 10  # `####`·`##` 뒤 공백 없음은 본문


def test_chunk_id_follows_doc_version_and_chapter_defaults_come_from_embed_text():
    cs = chunk_markdown({"doc_id": "T-DOC-002", "title": "제목", "doc_version": "v2.3"}, "## 장\n본문", cut_by(TOK))
    assert cs[0].chunk_id == "T-DOC-002::v2.3::c001"
    assert cs[0].embed_text == "[제목 | ch00 공통·미분류 | 장]\n본문"


def test_empty_chapter_keys_are_kept_as_the_script_does_but_missing_keys_get_defaults():
    (c,) = chunks("## 장\n본문", chapter_id="", chapter_name="")
    assert c.embed_text == "[시험 규정 |   | 장]\n본문"  # 스크립트 setdefault: 키가 있으면 빈 값도 그대로
    (c,) = chunks("## 장\n본문", chapter_id="", chapter_name=None)
    assert c.embed_text == "[시험 규정 |  공통·미분류 | 장]\n본문"


def test_crlf_body_gives_the_same_chunks_as_lf():
    body = doc("가" * 300, "나" * 100, "다" * 100, "라" * 900 + "\n\n" + "마" * 900)
    assert chunks(body.replace("\n", "\r\n")) == chunks(body)


def test_units_in_different_chapters_never_merge_but_same_chapter_ones_do():
    cs = chunks("## A\n### a\n" + "가" * 100 + "\n## B\n### b\n" + "나" * 100)
    assert [c.section_path for c in cs] == ["A > a", "B > b"]
    (c,) = chunks("## A\n### a\n" + "가" * 100 + "\n### b\n" + "나" * 100 + "\n### c\n" + "다" * 100)
    assert c.section_path == "A > a & b & c" and c.content == "가" * 100 + "\n\n" + "나" * 100 + "\n\n" + "다" * 100


@pytest.mark.parametrize("prev, cur, merged", [
    (279, 400, True), (280, 400, False),  # 앞 조각 280 미만이면 합침
    (300, 219, True), (300, 220, False),  # 지금 단위 220 미만이면 합침
    (279, 597, True), (279, 598, False),  # 합쳐(+4) 880 이하
    (730, 149, True), (730, 150, False),  # 150 미만 꼬리는 상한이 1,050 으로 늘어남(150 이면 880 그대로)
    (897, 149, True), (898, 149, False),  # 1,050 이하 / 1,051 (합친 뒤 880 을 넘으면 다시 나눔)
])
def test_merge_boundaries(prev, cur, merged):
    cs = chunks(doc("가" * prev, "나" * cur))
    paths = [c.section_path for c in cs]
    if merged:
        assert all(p.startswith("장 > 조0 & 조1") for p in paths)
        if prev + cur + 4 <= 880:
            assert cs[0].content == "가" * prev + "\n\n" + "나" * cur
    else:
        assert paths[0].startswith("장 > 조0") and paths[-1] == "장 > 조1" and not any("&" in p for p in paths)


def test_over_880_splits_at_blank_line_paragraphs_and_continues_numbering():
    a, b = ("가" * 400, "나" * 300)
    (one,) = chunks(doc(f"{a}\n\n{b}\n\n" + "다" * 176))  # 400+2+300+2+176 = 880 → 나누지 않음
    assert one.section_path == "장 > 조0"
    cs = chunks(doc(f"{a}\n\n{b}\n\n" + "다" * 177, "라" * 300))  # 881 → 나눔
    assert [c.section_path for c in cs] == ["장 > 조0 (분할 1/2)", "장 > 조0 (분할 2/2)", "장 > 조1"]
    assert [c.content for c in cs][:2] == [f"{a}\n\n{b}", "다" * 177]
    assert [c.chunk_id[-4:] for c in cs] == ["c001", "c002", "c003"]
    assert cs[1].embed_text.startswith("[시험 규정 | ch01 시험 장 | 장 > 조0 (분할 2/2)]\n")


@pytest.mark.parametrize("c, n", [(478, 2), (479, 3)])
def test_a_new_parts_first_paragraph_is_counted_without_the_blank_line_allowance(c, n):
    """기준 스크립트의 셈: 나눈 뒤 새 조각의 첫 문단은 글자 수 그대로, 이어 붙는 문단은 +2. 그래서 400+478+2 = 880 은 한 조각."""
    cs = chunks(doc("가" * 800 + "\n\n" + "나" * 400 + "\n\n" + "다" * c))
    assert len(cs) == n and cs[1].content.startswith("나" * 400) and (n == 2) == (len(cs[1].content) == 880)


def test_paragraphs_are_cut_of_surrounding_spaces_and_counting_restarts_after_a_big_table():
    cs = chunks(doc("가" * 500 + "\n\n  " + "나" * 500))
    assert [c.content for c in cs] == ["가" * 500, "나" * 500]
    cs = chunks(doc("가" * 400 + "\n\n" + table(12, 98) + "\n\n" + "나" * 400 + "\n\n" + "다" * 400))
    assert lens(cs) == [400, 1100, 110 + 2 + 400 + 2 + 400]  # 가, 표 앞 11행, 표 꼬리 1행(150 미만)이 뒤 나+다 앞에 붙음
    assert cs[2].content.startswith("| a |\n|---|")


def test_long_paragraph_without_blank_line_is_cut_at_880_characters():
    assert lens(chunks(doc("가" * 2000))) == [880, 880, 240]  # 줄·문장·공백 경계가 없으면 글자로
    assert lens(chunks(doc("가" * 1500 + "\n\n" + "나" * 100))) == [880, 620 + 2 + 100]
    (c,) = chunks(doc("첫 줄입니다.\n" + "가" * 500 + "\n" + "나" * 300))  # 줄 경계로 자르고 줄바꿈으로 다시 묶음
    assert c.content == "첫 줄입니다.\n" + "가" * 500 + "\n" + "나" * 300
    cs = chunks(doc("가" * 500 + "\n" + "나" * 500))
    assert [c.content for c in cs] == ["가" * 500, "나" * 500]


@pytest.mark.parametrize("b, c, merged", [
    (800, 149, True), (800, 150, False),  # 나눈 마지막 글 문단이 150 미만이면 앞 조각에 붙음
])
def test_orphan_tail_of_a_split_joins_the_previous_part(b, c, merged):
    cs = chunks(doc("가" * 800 + "\n\n" + "나" * b + "\n\n" + "다" * c))
    n = 2 if merged else 3
    assert [x.section_path for x in cs] == [f"장 > 조0 (분할 {i}/{n})" for i in range(1, n + 1)]
    assert lens(cs) == ([800, b + 2 + c] if merged else [800, b, c])


def test_short_part_joins_the_next_part_first_and_not_a_table_before_it_unless_tiny():
    assert lens(chunks(doc("가" * 100 + "\n\n" + "나" * 800 + "\n\n" + "다" * 800))) == [100 + 2 + 800, 800]  # 다음 조각 앞에
    assert lens(chunks(doc("가" * 800 + "\n\n" + "나" * 100))) == [800 + 2 + 100]  # 다음이 없으면 앞 조각 뒤에
    assert lens(chunks(doc("|" + "가" * 799 + "\n\n" + "나" * 100))) == [800, 100]  # 앞이 표면 안 붙음
    assert lens(chunks(doc("|" + "가" * 799 + "\n\n" + "나" * 39))) == [800 + 2 + 39]  # 40자 미만은 표 뒤에도 붙음


def test_heading_only_part_is_joined_or_dropped():
    cs = chunks(doc("가" * 875 + "\n\n#### 소제목\n\n" + "나" * 800))  # 875+2+8 > 880 이라 제목 줄만 한 조각이 됨
    assert [c.content for c in cs] == ["가" * 875, "#### 소제목\n\n" + "나" * 800]  # 다음 조각 앞에 붙음


def test_token_budget_splits_a_part_that_fits_in_characters():
    (one,) = chunks(doc("가" * 880))  # 가 = 0.5 토큰
    cs = chunks(doc("나" * 880 + "\n\n" + "다" * 149))  # 나·다 = 1 토큰. 꼬리가 붙어 1,030 토큰 → 예산 넘어 다시 나눔
    assert lens(cs) == [880, 149] and all(len(TOK.encode("passage: " + c.embed_text).ids) <= 1024 for c in cs)


def test_table_up_to_1100_stays_in_one_chunk_and_bigger_ones_split_by_row_with_header():
    (one,) = chunks(doc("가" * 50 + "\n\n" + table(23, 42)))  # 표 1,000자 → 앞 문단과 함께 한 조각(1,052 > 880 이어도)
    assert len(one.content) == 50 + 2 + 1000
    (whole,) = chunks(doc(table(11, 98)))
    assert len(whole.content) == 1100 and whole.section_path == "장 > 조0"
    big = table(11, 98).replace("가" * 94, "가" * 95, 1)  # 1,101자: 마지막 행이 못 들어감
    cs = chunks(doc(big))
    head, rows = big.split("\n", 2)[:2], big.split("\n")[2:]
    assert [c.section_path for c in cs] == ["장 > 조0 (분할 1/2)", "장 > 조0 (분할 2/2)"]
    assert [c.content.split("\n")[:2] for c in cs] == [head, head]  # 조각마다 머리 2줄
    assert [c.content.split("\n")[2:] for c in cs] == [rows[:10], rows[10:]]  # 행 순서 그대로
    assert lens(chunks(doc(table(22, 98)))) == [1100, 1100]  # 두 번째 조각부터도 머리 2줄 포함 정확히 1,100자까지


def test_big_table_after_text_is_cut_from_it_and_a_table_without_header_stays_whole():
    cs = chunks(doc("가" * 100 + "\n\n" + table(12, 98)))
    assert lens(cs) == [100, 1100, 110]  # 행이 11개(정확히 1,100자)까지 한 조각에 들어감
    assert len(cs) == 3 and cs[1].content.startswith("| a |\n|---|") and cs[2].content.startswith("| a |\n|---|")
    no_head = "\n".join("|" + "가" * 50 + "|" for _ in range(30))  # 구분선(---) 줄이 없는 1,500자 표
    assert lens(chunks(doc(no_head))) == [len(no_head)]


@pytest.mark.parametrize("n, fails", [(999, False), (1000, True)])
def test_more_than_999_chunks_fail_the_document(n, fails):
    body = "\n".join(f"### 조{i}\n" + "가" * 300 for i in range(n))  # 300자씩이라 서로 합쳐지지 않음
    if fails:
        with pytest.raises(TooManyChunks, match="T-DOC-001"):
            chunks(body)
    else:
        cs = chunks(body)
        assert len(cs) == 999 and cs[-1].chunk_id == "T-DOC-001::v1.0::c999"


def check_passages(cs, cap=1024):
    counts = [len(TOK.encode("passage: " + c.embed_text).ids) for c in cs]
    assert counts and max(counts) <= cap
    return counts


@pytest.mark.parametrize(("size", "legacy_tokens"), [(109, 1024), (189, 1104), (245, 1160)])
def test_final_passage_includes_long_section_and_splits_only_above_limit(size, legacy_tokens):
    chapter, content = "나" * 900, "다" * size
    legacy_embed = f"[시험 규정 | ch01 시험 장 | {chapter}]\n{content}"
    assert len(TOK.encode("passage: " + legacy_embed).ids) == legacy_tokens
    cs = chunks(f"## {chapter}\n{content}\n\n## 별도 장\n짧은 본문")
    repaired = cs[:-1]
    assert cs[-1].section_path == "별도 장" and cs[-1].content == "짧은 본문"
    assert "".join(c.content for c in repaired) == content
    if legacy_tokens == 1024:
        (whole,) = repaired
        assert whole.section_path == chapter and whole.embed_text == legacy_embed
    else:
        assert len(repaired) > 1
        assert [c.section_path for c in repaired] == [f"{chapter} (분할 {i}/{len(repaired)})" for i in range(1, len(repaired) + 1)]
    check_passages(cs)


def test_final_passage_splits_a_sentence_sequence_without_dropping_whitespace():
    chapter = "나" * 900
    sent = "가벼운 시험입니다. 세부 설명도 그대로 남깁니다."
    content = " ".join([sent] * 12)
    cs = chunks(f"## {chapter}\n{content}")
    assert len(cs) > 1 and "".join(c.content for c in cs) == content
    assert cs[0].content.endswith(".")
    check_passages(cs)


@pytest.mark.parametrize("rows", [
    ("| " + "다" * 65 + " |", "| " + "라" * 65 + " |"),
    ("| " + "다" * 170 + " |",),
])
def test_final_passage_leaves_room_for_the_table_heading_and_long_rows(rows):
    head = "| 열 | 값 |\n|---|---|"
    body = "\n".join((head, *rows))
    cs = chunks("## " + "나" * 900 + "\n" + body)
    assert len(cs) > 1 and all(c.content.startswith(head + "\n") for c in cs)
    fragments = [c.content[len(head) + 1:] for c in cs]
    assert ("\n" if len(rows) > 1 else "").join(fragments) == "\n".join(rows)
    check_passages(cs)


def test_final_passage_splits_the_table_header_itself_when_it_cannot_be_repeated():
    table_text = "| " + "다" * 75 + " |\n|---|\n| 원래 값 |"
    cs = chunks("## " + "나" * 970 + "\n" + table_text)
    assert len(cs) > 1 and "".join(c.content for c in cs) == table_text
    check_passages(cs)


def test_final_passage_keeps_the_law_lead_in_the_budget_and_retains_the_body():
    lead = "조문의 첫 문장은 여기에 있습니다."
    content = f"{lead}\n\n" + "다" * 196
    prefix = f"[상위 조문] {lead}\n\n"
    cs = chunks("## " + "나" * 850 + f"\n{content}\n\n## 부칙\n제외하는 글", doc_id="LAW-API-TEST")
    assert len(cs) > 1 and not cs[0].content.startswith(prefix)
    assert all(c.content.startswith(prefix) and "부칙" not in c.section_path for c in cs[1:])
    assert cs[0].content + "".join(c.content.removeprefix(prefix) for c in cs[1:]) == content
    check_passages(cs)


def test_final_passage_rechecks_number_width_at_a_configured_limit():
    chapter, content = "절" * 9, "다" * 4000
    cs = chunk_markdown(META, f"## {chapter}\n{content}", cut_by(TOK, 40))
    assert 100 < len(cs) <= 999
    assert [c.section_path for c in cs] == [f"{chapter} (분할 {i}/{len(cs)})" for i in range(1, len(cs) + 1)]
    assert "".join(c.content for c in cs) == content
    check_passages(cs, cap=40)


def test_final_passage_rejects_an_unsplittable_section_without_shortening_the_heading():
    with pytest.raises(ChunkTokenLimitExceeded, match="T-DOC-001"):
        chunks("## " + "나" * 1100 + "\n본문.")


def test_exact_limit_fits_without_the_provisional_numbered_header():
    chapter, content = "나" * 1008, "다"
    numbered = embed_text(META["title"], META["chapter_id"], META["chapter_name"], f"{chapter} (분할 99/99)", "")
    assert count_embed_tokens(TOK, numbered) > 1024
    (chunk,) = chunks(f"## {chapter}\n{content}")
    assert chunk.section_path == chapter and chunk.content == content
    assert check_passages([chunk]) == [1024]


@pytest.mark.parametrize("word", ["켰다", "섰다", "빨리"])
@pytest.mark.parametrize(("chapter", "limit"), [("나" * 1001, 1024), ("장", 24)])
def test_repair_finds_a_standalone_bpe_prefix_between_offsets(word, chapter, limit):
    body = word + "가나" + "다" * 6
    numbered = embed_text(META["title"], META["chapter_id"], META["chapter_name"], f"{chapter} (분할 1/2)", "")
    assert count_embed_tokens(TOK, numbered + word[0]) == limit + 1
    assert count_embed_tokens(TOK, numbered + word) == limit
    cs = chunk_markdown(META, f"## {chapter}\n{body}", cut_by(TOK, limit))
    assert [c.content for c in cs] == [word, "가", "나다"] + ["다"] * 5
    assert check_passages(cs, cap=limit) == [limit] * len(cs)


class CountedTokenizer:
    def __init__(self):
        self.sizes = []

    def __getattr__(self, name):
        return getattr(TOK, name)

    def encode(self, text, *args, **kwargs):
        self.sizes.append(len(text))
        return TOK.encode(text, *args, **kwargs)


def test_no_fitting_bpe_prefix_does_not_reencode_the_long_tail():
    heading = "나" * 1001 + " (분할 1/2)"
    header = embed_text(META["title"], META["chapter_id"], META["chapter_name"], heading, "")
    body = "🍒" + "다" * 16_000
    counted = CountedTokenizer()
    assert _fit_cut(body, lambda text: header + text, cut_by(counted)) == 0
    assert len(counted.sizes) <= 6
    assert max(counted.sizes) < 2_000


@pytest.mark.parametrize(("heading_size", "cell_size", "max_calls", "max_characters"), [
    (1100, 4096, 3, 4_000),
    (900, 16_000, 1200, 1_300_000),
])
def test_long_table_limits_tokenizer_work(heading_size, cell_size, max_calls, max_characters):
    head, row = "| 값 |\n|---|\n", f"| {'다' * cell_size} |"
    body = f"## {'나' * heading_size}\n{head}{row}"
    counted = CountedTokenizer()
    if heading_size == 1100:
        with pytest.raises(ChunkTokenLimitExceeded):
            chunk_markdown(META, body, cut_by(counted))
    else:
        cs = chunk_markdown(META, body, cut_by(counted))
        assert len(cs) == 173 and max(check_passages(cs)) == 1024
        assert all(c.content.startswith(head) for c in cs)
        assert "".join(c.content.removeprefix(head) for c in cs) == row
    assert len(counted.sizes) <= max_calls
    assert sum(counted.sizes) <= max_characters
    assert sum(size > 4096 for size in counted.sizes) <= 3


# --- 실데이터 대조(메인기획 정제 원문·조각 파일). 환경 변수가 없으면 건너뜀 ---

@pytest.mark.skipif(not (os.environ.get("RAG_REFINED_DOCS") and os.environ.get("RAG_CHUNKS_YAML")), reason="RAG_REFINED_DOCS·RAG_CHUNKS_YAML 이 없음")
def test_chunk_markdown_matches_the_published_chunks_files():
    """`RAG_REFINED_DOCS`(정제 원문 폴더) 전체를 쪼갠 결과가 `RAG_CHUNKS_YAML`(조각 파일. 현행·보관 두 파일이면 `:` 로 이음)의
    같은 `doc_id::version_tag` 조각과 같은지. 끝 줄바꿈은 YAML 블록 표기 때문에 파일 쪽에만 있어 뗍니다. 문서·조각 건수에 묶지 않음."""
    want: dict[str, list[dict]] = {}
    for f in os.environ["RAG_CHUNKS_YAML"].split(os.pathsep):
        for c in yaml.safe_load(Path(f).read_text(encoding="utf-8")):
            want.setdefault(c["chunk_id"].rsplit("::", 1)[0], []).append(c)
    seen = 0
    for path in sorted(Path(os.environ["RAG_REFINED_DOCS"]).rglob("*.md")):
        m = re.match(r"^---\r?\n(.*?)\r?\n---\r?\n(.*)$", path.read_text(encoding="utf-8"), flags=re.DOTALL)
        if path.name.lower() == "readme.md" or path.name.startswith((".", "_")) or not m:
            continue
        meta = {"version_tag": "v1.0", "chapter_id": "ch00", "chapter_name": "공통·미분류", **yaml.safe_load(m.group(1))}
        meta.setdefault("doc_version", meta.pop("version_tag"))  # COMPAT(version_tag): 정제본은 옛 키를 씀
        got = [(c.chunk_id, c.section_path, c.content, c.embed_text) for c in chunk_markdown(meta, m.group(2).strip(), cut_by(TOK))]
        exp = [tuple(c[k].rstrip("\n") for k in ("chunk_id", "section_path", "content", "embed_text"))
               for c in want.get(f"{meta['doc_id']}::{meta['doc_version']}", [])]
        assert got == exp, path.name
        seen += 1
    assert seen and seen == len(want)


# --- 메인기획 조각 규격(tests/reference) 대조 ---

def _ref_chunks(meta, body):
    from reference import chunking_reference as ref
    ref.set_tokenizer(TOK)
    full = {**meta, "version_tag": meta["doc_version"], "version_status": "active",  # COMPAT(version_tag): 규격 사본은 옛 키를 읽음
            "knowledge_pack": "", "dept_owner": "", "allowed_depts": [], "source_tier": 1}
    return [(c["chunk_id"], c["section_path"], c["content"], c["embed_text"]) for c in ref.build_chunks_for_doc(full, body)]


def _ours(meta, body):
    return [(c.chunk_id, c.section_path, c.content, c.embed_text) for c in chunk_markdown(meta, body, cut_by(TOK))]


def test_dummy_samples_match_the_spec():
    """메인기획 더미 7건(가상). 기대값은 규격 + 실제 토크나이저 결과(tests/fixtures/chunking_dummy.json 의 source 참고)."""
    data = json.loads((Path(__file__).parent.parent / "fixtures" / "chunking_dummy.json").read_text(encoding="utf-8"))
    for d in data["docs"]:
        exp = [tuple(c[k] for k in ("chunk_id", "section_path", "content", "embed_text")) for c in d["expected"]]
        meta = dict(d["meta"])
        meta.setdefault("doc_version", meta.pop("version_tag"))  # COMPAT(version_tag): 메인기획 더미는 옛 키를 씀
        assert _ours(meta, d["body"]) == exp == _ref_chunks(meta, d["body"]), meta["doc_id"]
    law = next(d for d in data["docs"] if d["meta"]["doc_id"].startswith("LAW-API-"))
    assert all("부칙" not in c["section_path"] for c in law["expected"]) and "## 부칙" in law["body"]
    assert law["expected"][1]["content"].startswith("[상위 조문] 제1조(목적)")


def _random_body(rng: random.Random) -> str:
    words = ["연차", "휴가는", "신청서를", "제출한다.", "승인", "받아야", "합니다.", "다만", "부서장은", "예외를", "둘", "수", "있다.",
             "Policy", "ERP-01", "1,000원", "(별표", "1)", "「규정」", "요."]
    def sent(n):
        return " ".join(rng.choice(words) for _ in range(n))
    def para():
        k = rng.random()
        if k < 0.15:
            rows = rng.randint(1, 60)
            return "\n".join(["| 항목 | 기준 |", "|---|---|", *(f"| {sent(rng.randint(1, 8))} | {sent(rng.randint(1, 40))} |" for _ in range(rows))])
        if k < 0.25:
            return "#### " + sent(3)
        if k < 0.35:
            return "\n".join(f"  {i}. {sent(rng.randint(5, 40))}" for i in range(1, rng.randint(2, 30)))
        if k < 0.42:
            return "".join(rng.choice("가나다라마바사") for _ in range(rng.randint(500, 3000)))  # 공백 없는 긴 글
        return sent(rng.choice([3, 10, 40, 120, 300, 700]))
    out = []
    for ch in range(rng.randint(1, 3)):
        out.append(f"## 제{ch + 1}장 {sent(2)}" if rng.random() < 0.9 else "## 부칙")
        for cl in range(rng.randint(1, 5)):
            out.append(f"### 제{cl + 1}조 ({sent(1)})")
            out.append("\n\n".join(para() for _ in range(rng.randint(1, 6))))
    return "\n\n".join(out)


@pytest.mark.parametrize("seed", range(300))
def test_random_documents_match_the_spec(seed):
    rng = random.Random(seed)
    meta = {**META, "doc_id": "LAW-API-T-001" if seed % 3 == 0 else "T-DOC-001"}
    body = _random_body(rng)
    assert _ours(meta, body) == _ref_chunks(meta, body)
    assert all(len(TOK.encode("passage: " + c[3]).ids) <= 1024 for c in _ours(meta, body))


# --- 분리 전 특성 시험: 기존 시험이 안 지나는 줄을 지나는 입력. 기대값은 쪼개기 책임 분리 전 결과 ---

LAW_META = {**META, "doc_id": "LAW-API-T-001"}


def _table(rows, head="| 항목 | 기준 |\n|---|---|"):
    return "\n".join([head, *rows])


def _sha_json(value):
    """test_chunking_corpus.py 의 sha_json 과 같은 직렬화."""
    data = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


@pytest.mark.parametrize(("meta", "body", "n"), [
    pytest.param(META, doc("| " + "가" * 1200 + " |\n|---|"), 1, id="two-line-table-over-1100"),
    pytest.param(META, doc("가" * 300 + " " + "나" * 1000), 2, id="last-space-before-half-cuts-by-chars"),
    pytest.param(META, doc(_table(["| " + "나" * 100 + " |"] * 10)), 2, id="table-within-1100-over-token-budget"),
    pytest.param(LAW_META, "## 제1장 총칙\n### 제1조(목적)\n제1조 이 규정은 목적을 정한다.\n\n" + _table(["| " + "가" * 1400 + " |"]),
                 1, id="law-short-first-part-is-dropped"),
    pytest.param(META, "## " + "나" * 700 + "\n" + "가나다 라마바 사아자 차카타 파하. " * 30, 2, id="sentence-within-budget"),
    pytest.param(META, "## " + "나" * 700 + "\n" + "읬닭 " * 280, 4, id="words-grouped-to-budget"),
])
def test_rare_paths_still_match_the_spec(meta, body, n):
    ours = _ours(meta, body)
    assert ours == _ref_chunks(meta, body) and len(ours) == n


P188_HEAD = "| 항목 | 기준 |\n|---|---|"
P188_ROWS = ["| 짧은 행 |", "| " + " ".join(["나나나나"] * 80) + " |"]


@pytest.mark.parametrize(("body", "n", "sha"), [
    pytest.param(doc(_table(P188_ROWS), chapter="나" * 800), 4,
                 "a9723882cb6d221b0a22d57b4ec776fa4dae53805e915b211197775ce7aa5b4f", id="long-row-after-a-short-row"),
    pytest.param("## " + "나" * 800 + "\n" + "가" * 2000, 7,
                 "69c4cc8370633db8acaedf000fb2666258e7a9c66e790ca6c9952bdc7d2f75b6", id="half-token-chars-at-min-budget"),
    pytest.param("## " + "나" * 770 + "\n" + "🍒다" * 700, 28,
                 "8107e589c8708876cd68fd1c5acb8206d736da28770ecb290fd8154588fdc539", id="bpe-offsets-need-binary-search"),
])
def test_repaired_inputs_keep_their_result(body, n, sha):
    """최종 상한 보정이 도는 입력이라 규격과 다른 것이 정상. 결과 전체는 해시로, 실패 원인은 경로 · 상한 · 본문 단언으로 봄."""
    rows = _ours(META, body)
    chapter, text = body.split("\n", 1)
    path = chapter[3:] + (" > 조0" if text.startswith("### 조0\n") else "")
    assert [r[1] for r in rows] == [f"{path} (분할 {i}/{n})" for i in range(1, n + 1)]
    assert max(count_embed_tokens(TOK, r[3]) for r in rows) <= 1024 and rows != _ref_chunks(META, body)
    if text.startswith("### 조0\n"):  # 표: 조각마다 머리 2줄, 낱말 순서는 원문 그대로
        assert all(r[2].startswith(P188_HEAD + "\n") for r in rows)
        assert " ".join(r[2][len(P188_HEAD):].replace("|", " ") for r in rows).split() == " ".join(P188_ROWS).replace("|", " ").split()
    else:
        assert "".join(r[2] for r in rows) == text
    assert _sha_json([list(r) for r in rows]) == sha


def test_fit_cut_direct_results():
    assert _fit_cut(" \n ", lambda t: "[h]\n" + t, cut_by(TOK)) == 0  # 공백뿐
    assert _fit_cut("었aingΩthe👍다.섰Ω었습니다🍒1리Ω빨다.1", lambda t: "[h]\n" + t, cut_by(TOK, 22)) == 16  # 이분 탐색이 줄이는 쪽


@pytest.mark.parametrize(("body", "max_tokens", "error", "message"), [
    pytest.param("## 장\n" + "\n\n".join(["가" * 870] * 1000), 1024, TooManyChunks, "T-DOC-001: 조각 1000개 > 999",
                 id="one-section-1000-parts"),
    pytest.param("## " + "절" * 9 + "\n" + "다" * 12000, 40, TooManyChunks, "T-DOC-001: 조각 1000개 > 999",
                 id="repair-passes-999"),
    pytest.param("## " + "나" * 1008 + "\n다다", 1024, ChunkTokenLimitExceeded, "T-DOC-001: embedding input exceeds 1024 tokens",
                 id="no-cut-fits"),
])
def test_failures_keep_type_and_whole_message(body, max_tokens, error, message):
    with pytest.raises(error) as caught:
        chunk_markdown(META, body, cut_by(TOK, max_tokens))
    assert type(caught.value) is error and str(caught.value) == message


def test_law_chunks_are_numbered_past_999():
    """법령은 9,999 까지. 절이 여럿이어도, 한 절이 여러 조각이어도 같은 상한이고 999 까지의 번호는 세 자리 그대로."""
    law = META | {"doc_id": "LAW-API-000001"}

    def numbers(count):
        body = "".join(f"## 제{n}장\n{'가' * 20}\n" for n in range(count))
        return [c.chunk_id.rpartition("::")[2] for c in chunk_markdown(law, body, cut_by(TOK))]
    assert numbers(1000)[-2:] == ["c999", "c1000"] and numbers(1000)[:2] == ["c001", "c002"]
    assert len(chunk_markdown(law, "## 장\n" + "\n\n".join(["가" * 870] * 1000), cut_by(TOK))) == 1000
    assert numbers(9999)[-1] == "c9999"
    with pytest.raises(TooManyChunks, match="^LAW-API-000001: 조각 10000개 > 9999$"):
        numbers(10000)


def test_hook_repair_that_never_fits_ends_with_the_limit_error(monkeypatch):
    """시험 훅: `_split_overflow` 를 '늘 다 맞음'으로 바꿔야만 보정 고리 끝의 예외에 닿음(정상 흐름으로는 안 닿음)."""
    monkeypatch.setattr("rag_shared.chunking._split_overflow", lambda part, *_: (part, ""))
    with pytest.raises(ChunkTokenLimitExceeded) as caught:
        chunks("## " + "나" * 1008 + "\n다다")
    assert type(caught.value) is ChunkTokenLimitExceeded and str(caught.value) == "T-DOC-001: embedding input exceeds 1024 tokens"


# --- 함수 단위 규격 대조: 글 나누기 함수 하나하나를 규격 사본의 같은 함수와 씨앗 고정 무작위 입력으로 대조 ---

_WORDS = ["연차", "휴가는", "신청서를", "제출한다.", "승인", "받아야", "합니다.", "다만", "부서장은", "예외를", "둘", "수", "있다.",
          "Policy", "ERP-01", "1,000원", "(별표", "1)", "「규정」", "요.", "나나나나", "읬닭"]


def _words(rng, n):
    return " ".join(rng.choice(_WORDS) for _ in range(n))


def _gen_body(rng):
    """제목 줄 변형(`# ` · `####` · 공백 없음 · 들여쓰기 · 빈 제목)이 섞인 본문."""
    heads = ["# 문서", "## " + _words(rng, 2), "### " + _words(rng, 1), "#### 소제목", "##붙은 제목", "## ", "### ", "  ## 들여씀"]
    lines = [rng.choice(heads) if rng.random() < 0.3 else _words(rng, rng.randint(0, 12)) for _ in range(rng.randint(1, 40))]
    return ("\n".join(lines),)


def _gen_table(rng):
    """머리 2줄 · 1줄 · 없음, 행 수 · 길이, 빈 줄이 섞인 표(1,100 자 앞뒤)."""
    head = rng.choice([["| 항목 | 기준 |", "|---|---|"], ["| 항목 | 기준 |"], []])
    rows = [f"| {_words(rng, rng.randint(1, 6))} | {_words(rng, rng.choice([1, 5, 30, 90, 200]))} |" for _ in range(rng.randint(0, 30))]
    lines = head + rows
    if lines and rng.random() < 0.2:
        lines.insert(rng.randrange(len(lines)), "  ")
    return ("\n".join(lines) or "| 빈 |",)


def _gen_line(rng):
    k = rng.random()
    if k < 0.2:
        return "".join(rng.choice("가나다라마바사") for _ in range(rng.randint(100, 2000)))  # 공백 없음
    if k < 0.3:
        return "가" * rng.randint(100, 500) + " " + "나" * rng.randint(500, 1500)  # 마지막 공백이 절반 앞
    return _words(rng, rng.choice([3, 20, 80, 250, 400]))


def _gen_paragraph(rng):
    """부르는 쪽 조건대로 880 자를 넘는 표 아닌 문단."""
    lines = [_gen_line(rng)]
    while len("\n".join(lines)) <= 880:
        lines.append(_gen_line(rng))
    return ("\n".join(lines).strip(),)


def _gen_block(rng):
    kinds = [lambda: _gen_table(rng)[0], lambda: "\n".join(_gen_line(rng) for _ in range(rng.randint(1, 3))),
             lambda: "#### " + _words(rng, 2), lambda: _words(rng, rng.randint(1, 15))]
    return ("\n\n".join(rng.choice(kinds)() for _ in range(rng.randint(1, 8))),)


def _gen_part(rng):
    """작은 예산(180-400)으로 표 갈래(긴 행 낱말 자르기)와 글 갈래(문장 · 낱말 · 글자)를 모두 지나게."""
    if rng.random() < 0.5:
        rows = [f"| {_words(rng, rng.randint(1, 4))} | {_words(rng, rng.choice([2, 10, 40, 150, 300]))} |" for _ in range(rng.randint(1, 8))]
        part = "\n".join(["| 항목 | 기준 |", "|---|---|", *rows])
    else:
        part = "\n".join(_gen_line(rng) for _ in range(rng.randint(1, 3)))
    return (part, rng.randint(180, 400))


def _spec_pairs(ref):
    return {
        "sections": (_gen_body, ref.split_sections, _sections, 300),
        "table": (_gen_table, lambda t: ref.split_oversized_table(t, 1100), lambda t: _split_table(t, SIZES), 300),
        "paragraph": (_gen_paragraph, lambda p: ref.split_single_paragraph(p, 880), lambda p: _split_paragraph(p, SIZES), 200),
        "block": (_gen_block, lambda t: ref.split_oversized_block(t, 880), lambda t: _split_block(t, SIZES), 200),
        "tokens": (_gen_part, ref.split_to_token_budget, lambda part, budget: _split_tokens(TOK, part, budget, SIZES.orphan_tail_chars), 60),
    }


@pytest.mark.parametrize("name", ["sections", "table", "paragraph", "block", "tokens"])
def test_split_functions_match_the_spec_one_by_one(name):
    from reference import chunking_reference as ref
    ref.set_tokenizer(TOK)
    make, spec, ours, count = _spec_pairs(ref)[name]
    rng = random.Random(20261220)
    for i in range(count):
        args = make(rng)
        assert ours(*args) == spec(*args), (name, i)


def test_the_stored_text_of_a_version_splits_into_the_published_chunks():
    meta = {"doc_id": "D", "title": "정산: 기준", "chapter_id": "ch03", "chapter_name": "재무", "doc_type": "official_policy", "allowed_depts": ["FIN"]}
    body = "# 정산\n\n" + "\n".join(f"### 제{i}조\n" + f"{i} 조의 글입니다. " * 60 + "\n" for i in range(1, 6))
    published = chunk_markdown({**meta, "doc_version": "v1.2"}, body, cut_by(TOK))

    def again(raw):
        return version_chunks({"raw_markdown": raw, "doc_id": "D", "doc_version": "v1.2"}, cut_by(TOK))
    assert again(render_header(meta) + body) == {c.chunk_id: c for c in published} and len(published) > 3
    assert again("---\n: [\n---\n" + body).keys() == {c.chunk_id for c in published}  # 깨진 머리말
    assert again("") == {}


def _article(*paragraphs: str) -> str:
    return "## 장\n### 조\n" + "\n\n".join(paragraphs)


WORDS = " ".join(f"낱말{i}" for i in range(180))
ROWS = "\n".join(f"| 행{i:02d} | 값이 조금 긴 칸 {i:02d} |" for i in range(80))
LAW, LONG = {"doc_id": "LAW-API-1"}, {"title": "긴 제목 " * 210}  # LONG 은 머리가 길어 본문 예산이 body_min_tokens 로 정해짐
LEAD = "제2조(정의) 용어의 뜻은 이렇다"
NUMBERS = {  # 칸 → (바꿀 값, 머리말, 그 칸이 걸리는 본문)
    "target_min_chars": (100, {}, "## 장\n### 가\n" + "가" * 200 + "\n### 나\n" + "나" * 300),
    "target_max_chars": (500, {}, _article("가" * 700)),
    "short_unit_chars": (100, {}, "## 장\n### 가\n" + "가" * 400 + "\n### 나\n" + "나" * 200),
    "orphan_tail_chars": (20, {}, _article("가" * 860, "나" * 100)),
    "tail_merge_max_chars": (900, {}, "## 장\n### 가\n" + "가" * 860 + "\n### 나\n" + "나" * 140),
    "table_max_chars": (1060, {}, _article("| 가 | 나 |\n|---|---|\n" + ROWS)),
    "heading_extra_chars": (1, {}, _article("#### 소제목", "| 가 | 나 |\n|---|---|\n" + ROWS[:1078])),
    "tiny_chars": (1, {}, _article("끝 글입니다.", "| 가 | 나 |\n|---|---|\n" + ROWS[:1075])),
    "body_min_tokens": (600, LONG, _article(WORDS)),
    "law_lead_max_chars": (13, LAW, _article(LEAD, "가" * 870, "나" * 870)),
    "law_lead_min_chars": (30, LAW, _article(LEAD, "가" * 870, "나" * 870)),
    "lead_repeat_max_chars": (1, LAW | LONG, _article(f"{LEAD}\n이 법에서 쓰는 말\n{WORDS}")),
    "lead_repeat_prefix_chars": (40, LAW | LONG, _article(f"{LEAD}\n이 법에서 쓰는 말\n{WORDS}")),
}


@pytest.mark.parametrize("name", SIZES.model_dump())
def test_every_number_of_the_setting_changes_the_split(name):
    """설정의 칸 하나하나가 실제로 쓰임."""
    value, meta, body = NUMBERS[name]
    assert chunk_markdown(META | meta, body, cut_by(TOK, **{name: value})) != chunk_markdown(META | meta, body, cut_by(TOK))


def test_extreme_numbers_still_keep_every_word():
    """받는 값의 끝에서도 끝나고, 글이 빠지지 않음."""
    body = "## 장\n" + " ".join(f"낱말{i}" for i in range(150))
    small = dict(target_min_chars=1, target_max_chars=2, tail_merge_max_chars=2, table_max_chars=2, body_min_tokens=1)
    large = dict.fromkeys(SIZES.model_dump(), 10_000) | {"target_min_chars": 9_999}
    for sizes in (small, large, small | {"target_max_chars": 7, "tail_merge_max_chars": 7, "table_max_chars": 7, "orphan_tail_chars": 10_000}):
        made = chunk_markdown(META, body, cut_by(TOK, **sizes))
        assert "".join("".join(c.content for c in made).split()) == "".join(body.removeprefix("## 장").split())
