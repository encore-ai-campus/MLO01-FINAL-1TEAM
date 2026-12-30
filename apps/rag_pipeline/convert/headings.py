"""한 줄이 장 · 조 제목인지 가르고 제목만 떼어 냄. 형식과 관계없이 같은 규칙.

조각 나누기(`rag_shared/chunk_split.py`)는 `##` · `###` 줄을 본문에 넣지 않으므로, 제목 뒤의 글을 함께 제목으로 만들면 검색에서 사라집니다.
편 · 장 · 절 · 관의 겹침은 법령 변환과 같은 규칙(`rag_pipeline/clauses.py`)입니다.
"""
import re
from dataclasses import dataclass

from rag_pipeline.clauses import LEVELS, nested
from rag_pipeline.convert.attached import find_attached
from rag_pipeline.convert.blocks import Block

_NO = r"제\s*(\d+(?:\s*-\s*\d+)?)\s*"
_ARTICLE_NO = rf"{_NO}조(?:\s*의\s*(\d+))?"
_OPENING, _CLOSING = "([【（", ")]】）"
_ARTICLE = re.compile(rf"{_ARTICLE_NO}\s*[(\[【（]({nested(_OPENING, _CLOSING)})[)\]】）]")
_REMOVED = re.compile(rf"{_ARTICLE_NO}\s*(?:[<(\[]\s*)?삭\s*제(?![가-힣])")
_BARE_ARTICLE = re.compile(rf"{_ARTICLE_NO}")
_LEVEL = re.compile(rf"{_NO}([편장절관])(?:\s*의\s*(\d+))?([.:](?!\d)|(?=\s|$))")  # `제1장. 총칙` 도
_DOTTED = re.compile(rf"{_ARTICLE_NO}\s*([.:])\s+(\S.*)")  # `제1조. 목적`: 점이 있어 `제10조에 따른` 과 헷갈리지 않음
_DATE = r"\d{4}\s*[.년]\s*\d{1,2}\s*[.월]\s*\d{1,2}\s*[.일]?"
_SUPPLEMENT_NOTE = rf"[<(\[〈【（]{nested('<([〈【（', '>)]〉】）')}[>)\]〉】）](?:\s*<[^>]*>)*|제\s*\d+\s*호(?:[\s,]*{_DATE})?(?=\s|$)|{_DATE}(?=\s|$)"
_SUPPLEMENT = re.compile(rf"부\s*칙(?=[\s<(\[〈【（]|$)\s*({_SUPPLEMENT_NOTE})?")  # `부칙 <제12호, 2020. 1. 1.>` 까지만 제목
# `부칙 개정 때에는 이사회의 승인을 얻는다.` 는 문장. 시행일이나 `이 규정은 …` 으로 시작하는 글은 부칙의 본문
_ABOUT_SUPPLEMENT = re.compile(r"(?!이\s|본\s|제\s*\d|[①-⑳\d(<]|.*시\s*행).*다[.。]?$")
# 닫는 괄호 뒤가 이 꼴이면 다른 조를 가리키는 문장. `이 · 가` 는 뺌: `제1조(목적)이 규정은` 은 조문
_CITED = re.compile(r"(?:의|에|을|를|은|는|과|와|로|으로|에서|에게|에는|에도|부터|까지)(?=\s|$)|\s*[,，·ㆍ、]|\s*(?:및|또는|내지)\s|\s*제\s*\d+\s*[항호]")
_LEVEL_SENTENCE = re.compile(r"(?:및|또는|내지|의|에|에서)\s|.*(?:다|[.。])$")
_STARTS = re.compile(rf"{_NO}[조장]")
MAX_LEVEL_TITLE = 60
_NAME = re.compile(r"[(\[【（].*|(?![①-⑳\d]|제\s*\d|[가-하][.)]|[-•·※○□]).{1,20}(?<![.다])")  # 괄호로 시작하거나, 항목도 문장도 아닌 짧은 글
# `연차휴가는 15일로 함` 은 문장이라 이름이 아님. 같은 글자로 끝나는 이름은 법령과 사규에 나온 낱말만
# shortcut: 목록에 없는 이름(`운임`)은 제목이 되지 못하고 본문에 남음(`UNUSED_HEADING`). 그런 문서가 잦으면 낱말을 더함
_SENTENCE_END = re.compile(r".*[함됨임음](?<!위임)(?<!책임)(?<!선임)(?<!해임)(?<!퇴임)(?<!연임)(?<!중임)(?<!겸임)(?<!강임)(?<!전임)(?<!신임)(?<!재임)(?<!사임)(?<!배임)(?<!보임)(?<!투표함)(?<!서류함)")


@dataclass(frozen=True)
class Heading:
    """`level` 은 편 · 장 · 절 · 관의 자리(`LEVELS`), 조문은 None, 부칙은 -1, 별표 · 별지는 -2. `rest` 는 같은 줄에 붙어 있던 본문."""
    title: str
    rest: str = ""
    level: int | None = None


SUPPLEMENT, ATTACHED = -1, -2


def find_heading(line: str) -> Heading | None:
    line = line.strip()
    if attached := find_attached(line):
        return Heading(*attached, ATTACHED)
    if found := _SUPPLEMENT.match(line):
        return _supplement(found, line[found.end():])
    return _level(line) if _LEVEL.match(line) else _article(line)


def heading_of(block: Block) -> Heading | None:
    """문단의 제목. 표와, 표에서 푼 옆 칸의 글에는 제목 규칙을 쓰지 않음."""
    if not block.is_line:
        return None
    return find_heading(block.text) or _numbered(block)


def _numbered(block: Block) -> Heading | None:
    """번호 정의가 만든 `제1조` 는 다른 조를 가리키는 문장일 수 없으므로 괄호 제목이 없어도 조문."""
    if not (found := _BARE_ARTICLE.fullmatch(block.number)):
        return None
    rest = block.text.removeprefix(block.number).strip()
    named = _is_short_name(rest) and rest[0] not in _OPENING
    return Heading(f"{_article_no(found)}({rest})") if named else Heading(_article_no(found), rest)


def looks_like_heading(line: str) -> bool:
    """줄 맨 앞이 `제N조` · `제N장` 인지. 제목으로 쓰지 못했으면 경고로 셈."""
    return bool(_STARTS.match(line.strip()))


def number_only(line: str) -> bool:
    """`제N조` · `제N장` 만 있는 줄. 이름이 다음 줄에 있음."""
    line = line.strip()
    return bool(_BARE_ARTICLE.fullmatch(line) or _LEVEL.fullmatch(line))


def names_previous(line: str) -> bool:
    """번호만 있는 줄에 이어 붙일 이름인지: 괄호로 시작하거나 짧은 이름."""
    return _is_short_name(line.strip())


def _is_short_name(text: str) -> bool:
    return bool(_NAME.fullmatch(text)) and not _SENTENCE_END.fullmatch(text)


def join_name(number: str, name: str) -> str:
    """번호 줄과 이름 줄을 하나로. 조문의 이름에 괄호가 없으면 붙임."""
    number, name = number.strip(), name.strip()
    if _LEVEL.fullmatch(number) or name[0] in _OPENING:
        return f"{number} {name}"
    return f"{number}({name})"


def _supplement(found: re.Match, rest: str) -> Heading | None:
    if _CITED.match(rest):
        return None
    if not found[1] and _ABOUT_SUPPLEMENT.match(rest.strip()):
        return None
    if _BARE_ARTICLE.match(rest.strip()) and not _ARTICLE.match(rest.strip()):  # `부칙 제2조에 따른`
        return None
    return Heading(re.sub(r"^부\s*칙", "부칙", " ".join(found[0].split())), rest.strip(), SUPPLEMENT)


def _level(line: str) -> Heading | None:
    found = _LEVEL.match(line)
    inner = _BARE_ARTICLE.search(line, found.end())  # `제1장 총칙 제1조(목적) …` 이 한 줄
    if inner and not _ARTICLE.match(line, inner.start()):
        return None
    name = line[found.end():inner.start() if inner else None].strip()
    if not _is_name(name):
        return None
    branch = f"의{found[3]}" if found[3] else ""
    title = f"제{_digits(found[1])}{found[2]}{branch}{found[4]} {_unspaced(name)}".strip()
    return Heading(title, line[inner.start():] if inner else "", LEVELS.index(found[2]))


def _article(line: str) -> Heading | None:
    if found := _ARTICLE.match(line):
        rest = line[found.end():]
        if _CITED.match(rest):
            return None
        name, title = _article_no(found), " ".join(found[3].split())
        return Heading(f"{name}({_unspaced(title)})", rest.strip())
    if (found := _DOTTED.fullmatch(line)) and _is_name(found[4]):
        return Heading(f"{_article_no(found)}{found[3]} {_unspaced(found[4])}")
    if found := _REMOVED.match(line):
        return Heading(f"{_article_no(found)}(삭제)", line[found.end():].lstrip(" >)]"))
    return None


def _is_name(text: str) -> bool:
    return len(text) <= MAX_LEVEL_TITLE and not _LEVEL_SENTENCE.match(text)


def _article_no(found: re.Match) -> str:
    return f"제{_digits(found[1])}조" + (f"의{found[2]}" if found[2] else "")


def _digits(number: str) -> str:
    return "".join(number.split())


def _unspaced(name: str) -> str:
    """한 글자씩 벌려 쓴 이름을 붙임: `총  칙` → `총칙`."""
    words = name.split()
    return "".join(words) if len(words) > 1 and all(len(word) == 1 for word in words) else " ".join(words)
