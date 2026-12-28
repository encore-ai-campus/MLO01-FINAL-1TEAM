"""문서 쪼개기 (경계 계약 5.3). 메인기획 조각 규격(2026-11-25)의 `build_chunks_for_doc` 과 결과가 같아야 합니다.

머리말 읽기·내용 해시(5.2)·발행(4.2)은 이 모듈의 일이 아닙니다. 읽어 온 머리말(`meta`)과 머리말 뒤 본문을 받아 쪼개기만 합니다.
글 나누기 규칙(규격을 옮김)은 `chunk_split.py`, 이 모듈은 머리·`(분할 i/n)`·조각 ID·임베딩 입력 조립과 최종 상한 보장입니다.
토크나이저 · 상한 · 쪼개는 숫자는 한 벌(`Cut`)로 받습니다(기본값 없음: 빠뜨리면 조용히 다른 값으로 쪼갬). 조립한 임베딩 입력이 상한을 넘을 때만 규격에 없는 보정으로 더 나눕니다.
"""
import json
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from typing import Any

from tokenizers import Tokenizer

from rag_shared.chunk_split import SENTENCE_END, is_table_head, merge_sections, split_block, split_tokens
from rag_shared.embed_tokens import (
    PASSAGE_PREFIX,
    count_embed_tokens,
    encode_passage,
)
from rag_shared.embedding import embed_text
from rag_shared.policy_settings.index_profile import Chunking
from rag_shared.version_header import body_of, header_or_empty

MAX_CHUNKS = 999  # 한 버전의 조각 수 상한(조각 ID 의 `c{NNN}` 세 자리)
LAW_MAX_CHUNKS = 9999  # 법령은 네 자리까지. 999 까지는 같은 세 자리라 이미 매긴 번호는 그대로


class TooManyChunks(ValueError):
    """A document would exceed the chunk index of its kind (three digits, four for laws)."""


class ChunkTokenLimitExceeded(ValueError):
    """The required embedding context leaves no room to split the content."""


@dataclass(frozen=True)
class Cut:
    """쪼개는 데 쓰는 한 벌. `max_tokens` 는 `passage: ` 를 포함한 임베딩 입력 상한, `sizes` 는 회사 설정 `index_profile` 의 숫자."""
    tok: Tokenizer
    max_tokens: int
    sizes: Chunking


@dataclass(frozen=True)
class Chunk:
    chunk_id: str
    section_path: str
    content: str
    embed_text: str


@dataclass(frozen=True)
class _Owner:
    """조각의 문서와 그 조각 수 상한."""
    doc_id: str
    max_chunks: int

    def check(self, count: int) -> None:
        if count > self.max_chunks:
            raise TooManyChunks(f"{self.doc_id}: 조각 {count}개 > {self.max_chunks}")


def _fixed_header_overflows(tok: Tokenizer, header: str, max_tokens: int) -> bool:
    pre_tokenizer = tok.pre_tokenizer
    if pre_tokenizer is None or tok.normalizer is not None:
        return False
    full = PASSAGE_PREFIX + header
    spans = pre_tokenizer.pre_tokenize_str(full)
    if not spans:
        return False
    # KURE separates the closing punctuation/newline from the fixed earlier pieces.
    # A body may change the final piece's tokens, so leave them out of the lower bound.
    boundary, end = spans[-1][1]
    if boundary > len(full) - 2 or end != len(full):
        return False
    encoded = tok.encode(full)
    return sum(special or 0 < end <= boundary
               for special, (_, end) in zip(encoded.special_tokens_mask, encoded.offsets)) > max_tokens


def _fit_cut(text: str, passage: Callable[[str], str], cut_by: Cut) -> int:
    """Use token offsets from a growing prefix, then verify the standalone cut."""
    tok, max_tokens = cut_by.tok, cut_by.max_tokens
    first = len(text) - len(text.lstrip()) + 1
    last = len(text.rstrip())
    if first > last:
        return 0
    # Start at a normal short fragment and grow only while that prefix fits.
    size = min(len(text), max(first, min(cut_by.sizes.target_min_chars, max_tokens)))
    best = 0
    while True:
        sample = text[:size] if size == len(text) else text[:size].rstrip()
        full = passage(sample)
        encoded = encode_passage(tok, full)
        if len(encoded.ids) > max_tokens:
            break
        if size == len(text):
            return size
        if len(sample) < last:
            best = len(sample)
        size = min(len(text), size * 2)

    def fitting(cut: int) -> int:
        cut = len(text[:cut].rstrip())
        if first <= cut < last and count_embed_tokens(tok, passage(text[:cut])) <= max_tokens:
            return cut
        return 0

    # The in-budget offset is a hint. Re-encode the shorter form because BPE boundaries can move.
    origin = len(PASSAGE_PREFIX) + len(full) - len(sample)
    low = max(first, best + 1)
    high = min(last - 1, encoded.offsets[max_tokens - 1][1] - origin)
    best = _largest_fitting(fitting, low, high) or best
    if not best:
        ends = (end - origin for _, end in encoded.offsets if end >= origin + first)
        first_token_end = next(ends, first)
        if first_token_end != first and (cut := fitting(first_token_end)):
            return cut
        if cut := fitting(first):
            return cut
        # A standalone prefix can merge across the sample's first token boundary.
        next_token_end = next((end for end in ends if end > first_token_end), first_token_end)
        positions = (position for position in range(first + 1, min(next_token_end, last - 1) + 1)
                     if position != first_token_end and not text[position - 1].isspace())
        return _first_fitting(fitting, positions)

    # Keep the original split preferences within the fitting prefix.
    line = text.rfind("\n", 0, best + 1)
    sentence = max((m.start() for m in SENTENCE_END.finditer(text, 0, best + 1)), default=-1)
    boundaries = (boundary for boundary in (line, sentence, text.rfind(" ", 0, best + 1))
                  if first <= boundary and boundary >= best // 2)
    return _first_fitting(fitting, boundaries) or best


def _first_fitting(fitting: Callable[[int], int], positions: Iterator[int]) -> int:
    """앞에서부터 처음 맞는 자르기, 없으면 0. 게으르게 돌아 맞는 자리 뒤로는 `fitting` 을 부르지 않음."""
    return next(filter(None, map(fitting, positions)), 0)


def _largest_fitting(fitting: Callable[[int], int], low: int, high: int) -> int:
    """`fitting(high)` 먼저, 안 되면 low ~ high-1 이분 탐색. 맞는 자르기가 없으면 0."""
    if low > high:
        return 0
    if cut := fitting(high):
        return cut
    high -= 1
    best = 0
    while low <= high:
        middle = (low + high) // 2
        if cut := fitting(middle):
            best = cut
            low = middle + 1
        else:
            high = middle - 1
    return best


def _split_overflow(
    part: str, passage: Callable[[str], str], cut_by: Cut,
) -> tuple[str, str] | None:
    first, sep, rest = part.partition("\n")
    second, row_sep, rows = rest.partition("\n")
    if rows.strip() and is_table_head(first, second):
        head = first + sep + second
        cut = _fit_cut(rows, lambda text: passage(head + row_sep + text), cut_by)
        if cut == len(rows):
            return part, ""
        if cut:
            tail = rows[cut:]
            return head + row_sep + rows[:cut], head + ("" if tail.startswith("\n") else row_sep) + tail
    # A header that cannot be repeated within the cap is split as part of the original text.
    if cut := _fit_cut(part, passage, cut_by):
        return part[:cut], part[cut:]
    return None


def _fit_section(
    parts: list[str], render: Callable[[str, int, int], tuple[str, str, str]],
    cut_by: Cut, owner: _Owner,
) -> list[tuple[str, str, str]]:
    """`render(조각, i, 전체 수)` 는 (경로, 본문, 임베딩 입력). 상한을 넘으면 원래 조각부터 다시 나눔."""
    tok, max_tokens = cut_by.tok, cut_by.max_tokens

    def render_all(texts: list[str]) -> list[tuple[str, str, str]]:
        return [render(text, i, len(texts)) for i, text in enumerate(texts, 1)]

    def within_limit(full: str) -> bool:
        return count_embed_tokens(tok, full) <= max_tokens

    def fit(part: str, fitted: list[str], total: int) -> None:
        # 빈 조각도 한 번은 거침(do-while): 맞출 수 없으면 조용히 빠지지 않고 예외
        while True:
            i = len(fitted) + 1
            owner.check(i)
            def passage(text: str) -> str:
                return render(text, i, total)[2]

            split = _split_overflow(part, passage, cut_by)
            if split is None:
                raise ChunkTokenLimitExceeded(f"{owner.doc_id}: embedding input exceeds {max_tokens} tokens")
            fitting, part = split
            fitted.append(fitting)
            if not part:
                return

    owner.check(len(parts))
    rendered = render_all(parts)
    if all(within_limit(full) for _, _, full in rendered):
        return rendered

    # Replan from the original parts if the eventual suffix changes the available space.
    total = max(2, len(parts))
    while total <= owner.max_chunks:
        fitted: list[str] = []
        for original in parts:
            fit(original, fitted, total)
        rendered = render_all(fitted)
        if all(within_limit(full) for _, _, full in rendered):
            return rendered
        total = max(total + 1, len(fitted))
    raise ChunkTokenLimitExceeded(f"{owner.doc_id}: embedding input exceeds {max_tokens} tokens")


def chunk_markdown(meta: Mapping[str, Any], body: str, cut: Cut) -> list[Chunk]:
    """`meta` 는 `doc_id`·`title`·`doc_version` 이 필요하고 `chapter_id`·`chapter_name` 은 없으면 기본값(embed_text).
    분할 불가 시 ChunkTokenLimitExceeded, 999개(법령 9,999개) 초과 시 TooManyChunks."""
    tok, max_tokens, sizes = cut.tok, cut.max_tokens, cut.sizes
    merged = merge_sections(body, sizes)

    law = str(meta["doc_id"]).startswith("LAW-API-")
    owner = _Owner(meta["doc_id"], LAW_MAX_CHUNKS if law else MAX_CHUNKS)
    header = lambda section: embed_text(meta["title"], meta.get("chapter_id"), meta.get("chapter_name"), section, "")  # noqa: E731
    chunks: list[Chunk] = []
    for path, text in merged:
        if law and "부칙" in path:  # 법령 부칙 절은 넣지 않음
            continue
        lines = text.splitlines()
        lead = lines[0].strip()[:sizes.law_lead_max_chars] if lines else ""
        prefix = f"[상위 조문] {lead}\n\n" if law and len(lead) >= sizes.law_lead_min_chars else ""
        # 머리는 가장 긴 꼴(분할 99/99)로 셈. 머리 문자열 뒤 줄바꿈 + 접두어까지 같이 센 뒤 2를 더 뺌(규격의 셈)
        header_tokens = count_embed_tokens(tok, header(f"{path} (분할 99/99)") + prefix)
        if header_tokens > max_tokens and _fixed_header_overflows(tok, header(path), max_tokens):
            raise ChunkTokenLimitExceeded(f"{meta['doc_id']}: embedding input exceeds {max_tokens} tokens")
        budget = max(sizes.body_min_tokens, max_tokens - header_tokens - 2)
        parts = [q for p in split_block(text, sizes) for q in split_tokens(tok, p, budget, sizes.orphan_tail_chars)]
        # Keep the existing duplicate-lead rule before any repairs.
        skip_lead = bool(prefix) and _repeats_lead(parts, lead, sizes)
        if skip_lead:
            parts = parts[1:]

        # 고리 변수(path · prefix · skip_lead)를 늦게 묶지만 _fit_section 이 바로 다 쓰므로 안전
        def render(part: str, i: int, total: int) -> tuple[str, str, str]:
            section = f"{path} (분할 {i}/{total})" if total > 1 else path
            later = skip_lead or i > 1
            if later and not part.startswith("[상위 조문]"):
                part = prefix + part  # prefix 가 "" 이면 그대로
            return section, part, header(section) + part

        for section, part, full in _fit_section(parts, render, cut, owner):
            chunks.append(Chunk(f"{meta['doc_id']}::{meta['doc_version']}::c{len(chunks) + 1:03d}", section, part, full))
    owner.check(len(chunks))
    return chunks


def version_chunks(version: Mapping[str, Any], cut: Cut) -> dict[str, Chunk]:
    """저장한 판(`raw_markdown` · `doc_id` · `doc_version`)을 지금 규칙으로 다시 쪼갠 것(조각 ID → 조각). 쪼갤 수 없으면 빈 값.
    게시한 뒤 규칙이나 상한이 바뀌었으면 같은 번호의 글이 다름: 쓰는 쪽이 `archive_json` 의 SHA-256 으로 견줌"""
    raw = version["raw_markdown"]
    head = header_or_empty(raw)
    meta = {**head, "title": head.get("title") or "", "doc_id": version["doc_id"], "doc_version": version["doc_version"]}
    try:
        return {chunk.chunk_id: chunk for chunk in chunk_markdown(meta, body_of(raw), cut)}
    except (TooManyChunks, ChunkTokenLimitExceeded):
        return {}


def archive_json(version_id, doc_id: str, doc_version: str, chunks: Iterable[Mapping[str, Any]]) -> bytes:
    """지난 판 조각의 보관본(S3). SHA-256 이 `document_version.chunk_archive_sha256`. 한 글자만 달라져도 앞서 보관한 것과 달라짐."""
    rows = [{key: chunk[key] for key in ("chunk_id", "chunk_index", "section_path", "content")} for chunk in chunks]
    return json.dumps({"version_id": str(version_id), "doc_id": doc_id, "doc_version": doc_version, "chunks": rows},
                      ensure_ascii=False, separators=(",", ":")).encode()


def _repeats_lead(parts: list[str], lead: str, sizes: Chunking) -> bool:
    """여러 조각 가운데 짧은 첫 조각이 이미 `[상위 조문]` 머리(lead)에 들어 있는지."""
    if len(parts) < 2:
        return False
    first = parts[0].strip()
    return len(first) < sizes.lead_repeat_max_chars and lead.startswith(first[:sizes.lead_repeat_prefix_chars])
