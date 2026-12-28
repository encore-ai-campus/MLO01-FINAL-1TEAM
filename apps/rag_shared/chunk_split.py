"""규격의 글 나누기 규칙. 문서 메타 · 조각 ID · 임베딩 입력 · 최종 상한은 모름 — `chunking.py`. 숫자는 모두 회사 설정(`index_profile`)이 정함."""
import re

from tokenizers import Tokenizer

from rag_shared.embed_tokens import count_body_tokens
from rag_shared.policy_settings.index_profile import Chunking

SENTENCE_END = re.compile(r"(?<=[.!?다요])\s+")
_HEADING_ONLY = re.compile(r"#{1,4}\s+.*")


def _sections(body: str) -> list[tuple[str, str]]:
    """`##`(장)·`###`(조항) 제목으로 나눔. `# ` 제목 줄은 버리고, 경로는 `## 장 > ### 조항`(제목이 없으면 `본문`)."""
    out: list[tuple[str, str]] = []
    h2 = h3 = ""
    buf: list[str] = []

    def flush() -> None:
        text = "\n".join(buf).strip()
        if text:
            out.append((" > ".join(filter(None, (h2, h3))) or "본문", text))

    for line in body.splitlines():
        if line.startswith("# "):
            continue
        if line.startswith(("## ", "### ")):
            flush()
            buf.clear()
            title = line[3:].strip()  # `## 장` 은 3째 글자부터, `### 조항` 은 앞 공백이 strip 으로 빠짐
            h2, h3 = (title, "") if line.startswith("## ") else (h2, title)
        else:
            buf.append(line)
    flush()
    return out


def _is_table(text: str) -> bool:
    return text.lstrip().startswith("|")


def is_table_head(first: str, second: str) -> bool:
    """표 머리 2줄(첫 줄이 `|` 로 시작, 둘째 줄에 `---`)인지."""
    return _is_table(first) and "---" in second


def _split_table(table: str, sizes: Chunking) -> list[str]:
    """`table_max_chars` 를 넘는 표를 행 단위로 나누고 조각마다 머리 2줄을 다시 붙임. 머리가 표 모양이 아니면 그대로."""
    lines = [ln for ln in table.splitlines() if ln.strip()]
    if len(table) <= sizes.table_max_chars or len(lines) < 3:
        return [table]
    if not is_table_head(lines[0], lines[1]):
        return [table]
    head = "\n".join(lines[:2])
    parts: list[str] = []
    rows: list[str] = []
    size = len(head)
    for row in lines[2:]:
        if rows and size + len(row) + 1 > sizes.table_max_chars:
            parts.append("\n".join([head, *rows]))
            rows, size = [], len(head)
        rows.append(row)
        size += len(row) + 1
    return [*parts, "\n".join([head, *rows])] if rows else parts or [table]


def _split_paragraph(p: str, sizes: Chunking) -> list[str]:
    """`target_max_chars` 를 넘는 표 아닌 문단: 줄 → 문장 끝 → 마지막 공백(그 앞이 절반 미만이면 글자) 경계로 자르고, 줄바꿈으로 다시 묶음."""
    units: list[str] = []
    for ln in (ln for ln in p.splitlines() if ln.strip()):
        if len(ln) <= sizes.target_max_chars:
            units.append(ln)
            continue
        for s in filter(None, (s.strip() for s in SENTENCE_END.split(ln))):
            units += _cut_long(s, sizes.target_max_chars)
    out: list[str] = []
    cur: list[str] = []
    size = 0
    for u in units:
        if cur and size + len(u) + 1 > sizes.target_max_chars:
            out.append("\n".join(cur))
            cur, size = [u], len(u)
        else:
            cur.append(u)
            size += len(u) + (1 if size else 0)
    if cur:
        out.append("\n".join(cur))
    return out or [p]


def _cut_long(s: str, limit: int) -> list[str]:
    """문장 하나를 `limit` 자 안으로: 마지막 공백(그 앞이 절반 미만이면 글자) 경계로 자름."""
    units: list[str] = []
    while len(s) > limit:
        cut = s[:limit].rsplit(" ", 1)[0]
        if len(cut) < limit // 2:
            cut = s[:limit]
        units.append(cut.strip())
        s = s[len(cut):].strip()
    if s:
        units.append(s)
    return units


def split_block(text: str, sizes: Chunking) -> list[str]:
    """`target_max_chars` 를 넘는 단위를 문단 경계에서 나누고, `orphan_tail_chars` 미만이거나 제목 줄만 있는 조각을 이웃에 붙임."""
    if len(text) <= sizes.target_max_chars:
        return [text]
    paragraphs: list[str] = []
    for p in filter(None, (q.strip() for q in re.split(r"\n{2,}", text))):
        paragraphs += _split_paragraph(p, sizes) if not _is_table(p) and len(p) > sizes.target_max_chars else [p]
    parts: list[str] = []
    cur: list[str] = []
    size = 0  # 새 조각의 첫 문단은 +2 없이 세는 규격의 셈을 그대로 따름(결과를 같게)
    for p in paragraphs:
        table = _is_table(p)
        if table and len(p) > sizes.table_max_chars:
            parts += ["\n\n".join(cur)] if cur else []
            cur, size = [], 0  # cur 가 비어 있으면 size 도 이미 0
            parts += _split_table(p, sizes)
            continue
        if cur and size + len(p) + 2 > (sizes.table_max_chars if table else sizes.target_max_chars):
            parts.append("\n\n".join(cur))
            cur, size = [p], len(p)
        else:
            cur.append(p)
            size += len(p) + 2
    parts += ["\n\n".join(cur)] if cur else []

    merged: list[str] = []
    i = 0
    while i < len(parts):
        p = parts[i]
        heading = bool(_HEADING_ONLY.fullmatch(p))
        orphan = len(p) < sizes.orphan_tail_chars or heading
        cap = sizes.table_max_chars + (sizes.heading_extra_chars if heading or len(p) < sizes.tiny_chars else 0)
        if orphan and _fits_next(parts, i, p, cap):
            parts[i + 1] = f"{p}\n\n{parts[i + 1]}"  # 다음 조각 앞에 붙임
        elif orphan and _fits_prev(merged, p, cap, sizes.tiny_chars):
            merged[-1] = f"{merged[-1]}\n\n{p}"  # 안 되면 앞 조각 뒤에
        elif not heading:
            merged.append(p)  # 어디에도 못 붙인 제목 줄 조각은 버림
        i += 1
    return merged


def _fits_next(parts: list[str], i: int, p: str, cap: int) -> bool:
    return i + 1 < len(parts) and len(p) + 2 + len(parts[i + 1]) <= cap


def _fits_prev(merged: list[str], p: str, cap: int, tiny: int) -> bool:
    if not merged:
        return False
    joinable = not _is_table(merged[-1]) or len(p) < tiny
    return joinable and len(merged[-1]) + 2 + len(p) <= cap


def split_tokens(tok: Tokenizer, part: str, budget: int, orphan_tail_chars: int) -> list[str]:
    """본문 토큰(특수 토큰 없음)이 budget 을 넘는 조각을 더 나눔. 표는 행(넘치는 행은 낱말), 글은 줄 → 문장 → 낱말 → 글자."""
    n = lambda s: count_body_tokens(tok, s)  # noqa: E731
    if n(part) <= budget:
        return [part]
    lines = [ln for ln in part.splitlines() if ln.strip()]
    if len(lines) >= 3 and is_table_head(lines[0], lines[1]):
        return _split_table_tokens(tok, lines, budget) or [part]

    units: list[str] = []
    for ln in lines:
        if n(ln) <= budget:
            units.append(ln)
            continue
        for s in filter(None, (s.strip() for s in SENTENCE_END.split(ln))):
            units += _sentence_units(tok, s, budget)
    out: list[str] = []
    cur: list[str] = []
    for u in units:
        if cur and n("\n".join(cur + [u])) > budget:
            out.append("\n".join(cur))
            cur = [u]
        else:
            cur.append(u)
    if cur:
        out.append("\n".join(cur))
    if (len(out) >= 2 and len(out[-1]) < orphan_tail_chars and not _is_table(out[-1]) and not _is_table(out[-2])
            and n(out[-2] + "\n" + out[-1]) <= budget):
        out[-2:] = [f"{out[-2]}\n{out[-1]}"]
    return out or [part]


def _split_table_tokens(tok: Tokenizer, lines: list[str], budget: int) -> list[str]:
    """표 조각을 행 단위로(넘치는 행은 낱말 단위로) budget 안에 나누고 조각마다 머리 2줄을 다시 붙임."""
    head = lines[0] + "\n" + lines[1]
    head_toks = count_body_tokens(tok, head)
    row_budget = max(180, budget - head_toks - 10)
    tables: list[str] = []
    rows: list[str] = []
    toks = head_toks
    for row in lines[2:]:
        rt = count_body_tokens(tok, row)
        if rt > row_budget:
            tables += [head + "\n" + "\n".join(rows)] if rows else []
            rows, toks = [], head_toks  # rows 가 비어 있으면 toks 도 이미 head_toks
            tables += _split_long_row(tok, head, row, row_budget)
            continue
        if rows and toks + rt + 1 > budget:
            tables.append(head + "\n" + "\n".join(rows))
            rows, toks = [row], head_toks + rt
        else:
            rows.append(row)
            toks += rt + 1
    if rows:
        tables.append(head + "\n" + "\n".join(rows))
    return tables


def _split_long_row(tok: Tokenizer, head: str, row: str, row_budget: int) -> list[str]:
    """row_budget 을 넘는 행 하나를 낱말 단위로 나누고 조각마다 머리를 붙임."""
    tables: list[str] = []
    seg: list[str] = []
    for w in row.strip("| ").split(" "):
        if seg and count_body_tokens(tok, "| " + " ".join(seg + [w]) + " |") > row_budget:
            tables.append(head + "\n| " + " ".join(seg) + " |")
            seg = [w]
        else:
            seg.append(w)
    if seg:
        tables.append(head + "\n| " + " ".join(seg) + " |")
    return tables


def _sentence_units(tok: Tokenizer, s: str, budget: int) -> list[str]:
    """문장 하나를 budget 안으로: 그대로 → 낱말 → 글자."""
    n = lambda text: count_body_tokens(tok, text)  # noqa: E731
    if n(s) <= budget:
        return [s]
    units: list[str] = []
    words: list[str] = []
    for w in s.split(" "):
        if words and n(" ".join(words + [w])) > budget:
            units.append(" ".join(words))
            words = [w]
        else:
            words.append(w)
    if words:
        rem = " ".join(words)
        while n(rem) > budget:
            cut = max(100, int(len(rem) * budget / max(1, n(rem))) - 20)
            units.append(rem[:cut].strip())
            rem = rem[cut:].strip()
        if rem:
            units.append(rem)
    return units


def merge_sections(body: str, sizes: Chunking) -> list[tuple[str, str]]:
    """제목으로 나눈 절 가운데 짧은 것을 같은 장의 앞 절에 합침. 합친 경로는 `앞 경로 & 조항`."""
    merged: list[tuple[str, str]] = []
    for path, text in _sections(body):
        if merged and _joins(merged[-1], path, text, sizes):
            prev_path, prev = merged[-1]
            merged[-1] = (f"{prev_path} & {path.split(' > ')[-1]}", f"{prev}\n\n{text}")
            continue
        merged.append((path, text))
    return merged


def _joins(last: tuple[str, str], path: str, text: str, sizes: Chunking) -> bool:
    prev_path, prev = last
    if prev_path.split(" > ")[0] != path.split(" > ")[0]:  # 같은 장 안에서만
        return False
    cap = sizes.tail_merge_max_chars if len(text) < sizes.orphan_tail_chars else sizes.target_max_chars
    if len(prev) + len(text) + 4 > cap:
        return False
    return len(prev) < sizes.target_min_chars or len(text) < sizes.short_unit_chars
