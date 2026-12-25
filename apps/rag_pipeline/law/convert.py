"""법제처의 답(법령 JSON · 행정규칙 XML) → 조문 글. 바깥 호출도 DB 도 없는 순수 함수만.

글은 `# 이름` · `## 장 · 절` · `### 제N조의M (제목)` 꼴이고, 부칙과 별표는 넣지 않음(보관한 원본에 있음).
"""
import json
import re
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date

from rag_pipeline.law.ports import LawText

LEVELS = "편장절관속항"
_LEVEL = re.compile(r"제\d+(?:-\d+)?([편장절관])(?:의\d+)?(?=\s|<|$)")
_LAW_LEVEL = re.compile(r"제\d+([편장절관속항])(?:의\d+)?(?=\s|<|$)")  # 법령의 제목 칸에만: 다른 글의 `제1항 …` 은 인용
_TITLE = r"\(((?:[^()]|\([^()]*\))*)\)"  # 제목 안의 괄호 한 겹까지: 제3조(전자(세금)계산서)
_RULE_ARTICLE = re.compile(rf"(제\d+(?:-\d+)?조(?:의\d+)?)\s*(?:{_TITLE}|(삭\s*제))")
_REMOVED = re.compile(r"제\d+조(?:의\d+)?\s*삭\s*제")
_BARE = re.compile(r"제\d+조(?:의\d+)?")
_ROMAN = re.compile(r"([Ⅰ-Ⅻ]+|[IVX]+)\s*[.．]\s*(.+)")  # 첫 제목만 영문 I 로 적힌 규칙이 있음
_IMAGE = re.compile(r"<img\b[^>]*>(?:\s*<img\b[^>]*>)*", re.I)
IMAGE_MARK = "[수식/도표 원문 참조]"  # 법령 팩과 같은 글자
_NOTE = re.compile(r"\s*<[^<>]*>")  # 제목 뒤의 <개정 2009.12.31>
_EFFECT = re.compile("위헌|헌법불합치|유효함")  # 조문의 효력을 바꾸는 참고자료. `[본조신설 …]` 같은 이력만 있는 것은 넣지 않음
_CLAUSES = (("항", ""), ("호", "  "), ("목", "    "))
WHOLE = "본문"
LAW_ORG, RULE_ORG = "법제처 국가법령정보센터", "법제처 행정규칙"


class LawFormatError(ValueError):
    """답이 약속한 모양이 아님. 글에는 까닭의 이름만 두고 답의 내용을 넣지 않음."""


@dataclass(frozen=True)
class _Unit:
    """조문 하나(`heading` 이 `### ` 뒤의 글) 또는 장 · 절 제목 하나(`level` 이 `LEVELS` 의 자리)."""
    heading: str
    text: str = ""
    level: int | None = None


def law_number(raw: object) -> str:
    """바뀌지 않는 번호는 저장소 경로와 청크 ID 에 들어가므로 숫자만."""
    text = str(raw or "").strip()
    if not re.fullmatch(r"[0-9]{1,20}", text):
        raise LawFormatError("BAD_NUMBER")
    return text


def law_day(raw: object) -> date:
    text = str(raw or "").strip()
    try:
        if re.fullmatch(r"[0-9]{8}", text):
            return date.fromisoformat(text)
    except ValueError:
        pass
    raise LawFormatError("BAD_DATE")


def listed(value: object) -> list:
    """법제처의 JSON 은 하나뿐이면 목록이 아니라 그 값을 그대로 줌."""
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _flat(value: object) -> str:
    """글, 또는 줄마다 나뉜 (겹친) 목록."""
    if isinstance(value, list):
        return "\n".join(map(_flat, value))
    return value if isinstance(value, str) else ""


def _clean(text: str) -> str:
    """그림은 자리를 알리는 글로 바꾸고(이어진 것은 하나로) 빈 줄을 하나로. 줄 첫머리의 `#` 은 제목으로 읽히지 않게 한 칸 밀어 둠."""
    text = _IMAGE.sub(IMAGE_MARK, re.sub(r"</img\s*>", "", text, flags=re.I))
    lines = [line.rstrip() for line in text.splitlines()]
    text = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    return re.sub(r"^#", " #", text, flags=re.M)


def _level_unit(line: str, pattern: re.Pattern = _LEVEL) -> _Unit | None:
    found = pattern.match(line)
    return _Unit(" ".join(_NOTE.sub("", line).split()), level=LEVELS.index(found[1])) if found else None


def _render(title: str, units: list[_Unit]) -> tuple[int, str]:
    """(조문 수, 글). 조문이 하나도 달리지 않은 장 · 절 제목은 내지 않음."""
    blocks, stack, shown, count = [f"# {title}"], {}, None, 0
    for unit in units:
        if unit.level is not None:
            stack = {k: v for k, v in stack.items() if k < unit.level} | {unit.level: unit.heading}
            continue
        chapter = " · ".join(stack.values())
        if chapter and chapter != shown:
            blocks.append(f"## {chapter}")
        shown = chapter
        blocks.append(f"### {unit.heading}\n{unit.text}")
        count += 1
    return count, "\n\n".join(blocks) + "\n"


# ---- 법령(JSON)

def _clause_lines(node: dict, kinds=_CLAUSES) -> Iterator[str]:
    (kind, indent), *rest = kinds
    for item in listed(node.get(kind)):
        if text := _flat(item.get(f"{kind}내용")).strip():
            yield indent + text
        if rest:
            yield from _clause_lines(item, rest)


def _untitled(lead: str, note: str) -> str:
    """제목이 없는 조문의 제목 자리: 삭제됐거나, 번호만 남고 다른 조로 옮겨 갔거나."""
    if _REMOVED.match(lead):
        return "삭제"
    return "이동" if _BARE.fullmatch(lead) and "이동" in note else ""


def _law_units(node: dict) -> list[_Unit]:
    lead = _flat(node.get("조문내용")).strip()
    if node.get("조문여부") != "조문":
        return [unit for line in lead.splitlines() if (unit := _level_unit(line.strip(), _LAW_LEVEL))]
    branch = str(node.get("조문가지번호") or "").strip()
    name = f"제{law_number(node.get('조문번호'))}조" + (f"의{law_number(branch)}" if branch else "")
    note = _flat(node.get("조문참고자료")).strip()
    title = _flat(node.get("조문제목")).strip() or _untitled(lead, note)
    text = _clean("\n\n".join([lead, *_clause_lines(node), *([note] if _EFFECT.search(note) else [])]))
    return [_Unit(f"{name} ({title})" if title else name, text)]


def _ministry(value: object) -> str:
    names = [v.get("content", "") if isinstance(v, dict) else str(v) for v in listed(value)]
    return ", ".join(filter(None, names))


def from_law_json(raw: bytes) -> LawText:
    try:
        law = json.loads(raw)["법령"]
        base = law["기본정보"]
        nodes = listed(law["조문"]["조문단위"])
        units = [unit for node in nodes for unit in _law_units(node)]
        title = _flat(base["법령명_한글"]).strip()
        number, days = law_number(base["법령ID"]).zfill(6), (law_day(base["시행일자"]), law_day(base["공포일자"]))
        ministry = _ministry(base.get("소관부처"))
    except LawFormatError:
        raise
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        raise LawFormatError("NOT_LAW_JSON") from None
    count, markdown = _render(title, units)
    return LawText(number, None, title, f"{LAW_ORG} ({ministry})", *days, True, count, markdown)


# ---- 행정규칙(XML)

def _rule_unit(text: str) -> _Unit | None:
    """첫 줄이 조문이나 장 · 절 제목인 글 하나."""
    if found := _RULE_ARTICLE.match(text):
        name, title, removed = found.groups()
        return _Unit(f"{name} ({'삭제' if removed else ' '.join(title.split())})", _clean(text))
    return _level_unit(text) if "\n" not in text.strip() else None


def _by_heading(text: str, starts) -> list[str]:
    """`starts` 가 참인 줄마다 새 글을 시작함. 첫 제목 앞의 글도 하나로 돌려줌."""
    parts: list[list[str]] = [[]]
    for line in text.splitlines():
        if starts(line.strip()):
            parts.append([])
        parts[-1].append(line)
    return [joined for part in parts if (joined := "\n".join(part).strip())]


def _is_unit_start(line: str) -> bool:
    return bool(_RULE_ARTICLE.match(line) or _LEVEL.match(line))


def _roman_unit(text: str) -> _Unit:
    first = text.splitlines()[0].strip()
    if not (found := _ROMAN.fullmatch(first)):
        return _Unit(WHOLE, _clean(text))
    words = found[2].split()
    name = "".join(words) if all(len(w) == 1 for w in words) else " ".join(words)  # '정  의' → '정의'
    return _Unit(f"{found[1]} ({name})", _clean(text))


def _single_cell(text: str) -> list[_Unit]:
    """칸이 하나인 규칙: 줄 첫머리의 조문 → 로마 숫자 제목 → 전체를 '본문' 하나로."""
    parts = _by_heading(text, _is_unit_start)
    units = [_rule_unit(part) for part in parts]
    names = [unit.heading.split(" ")[0] for unit in units if unit and unit.level is None]
    if not names:
        return [_roman_unit(part) for part in _by_heading(text, _ROMAN.fullmatch)]
    if None in units:
        raise LawFormatError("UNKNOWN_CELL")
    if len(set(names)) != len(names):  # 다른 법을 인용한 줄을 조문으로 잘못 나눴을 수 있음
        raise LawFormatError("DUPLICATE_ARTICLE")
    return units


def _rule_units(cells: list[str]) -> list[_Unit]:
    if len(cells) == 1:
        return _single_cell(cells[0])
    units = [_rule_unit(cell) for cell in cells]
    if None in units:
        raise LawFormatError("UNKNOWN_CELL")
    return units


def from_rule_xml(raw: bytes) -> LawText:
    try:
        root = ET.fromstring(raw.strip())
    except (ET.ParseError, ValueError, LookupError):
        raise LawFormatError("NOT_RULE_XML") from None
    base = root.find("행정규칙기본정보")
    if base is None:
        raise LawFormatError("NOT_RULE_XML")
    cells = [text for cell in root.iter("조문내용") if (text := (cell.text or "").strip())]
    title = base.findtext("행정규칙명", "").strip()
    count, markdown = _render(title, _rule_units(cells) if cells else [])
    return LawText(law_number(base.findtext("행정규칙ID")), int(law_number(base.findtext("행정규칙일련번호"))), title,
                   f"{RULE_ORG} ({base.findtext('소관부처명', '').strip()})", law_day(base.findtext("시행일자")), law_day(base.findtext("발령일자")),
                   base.findtext("현행여부", "").strip() == "Y", count, markdown)
