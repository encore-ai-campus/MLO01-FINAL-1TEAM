"""한 줄이 장 · 조 제목인지 가르고 제목만 떼어 냄. 형식과 관계없이 같은 규칙.

조각 나누기(`rag_shared/chunk_split.py`)는 `##` · `###` 줄을 본문에 넣지 않으므로, 제목 뒤의 글을 함께 제목으로 만들면 검색에서 사라집니다.
편 · 장 · 절 · 관의 겹침은 법령 변환(`law/convert.py`)과 같은 규칙입니다.
"""
import re
from dataclasses import dataclass

from rag_pipeline.law.convert import LEVELS

_NO = r"제\s*(\d+(?:\s*-\s*\d+)?)\s*"
_ARTICLE_NO = rf"{_NO}조(?:\s*의\s*(\d+))?"
_NEST = r"(?:[^()\[\]【】（）]|[(\[【（][^()\[\]【】（）]*[)\]】）])*"  # 제목 안의 괄호 한 겹까지
_ARTICLE = re.compile(rf"{_ARTICLE_NO}\s*[(\[【（]({_NEST})[)\]】）]")
_REMOVED = re.compile(rf"{_ARTICLE_NO}\s*[<(\[]?\s*삭\s*제(?![가-힣])")
_BARE_ARTICLE = re.compile(rf"{_ARTICLE_NO}")
_LEVEL = re.compile(rf"{_NO}([편장절관])(?:\s*의\s*(\d+))?(?:[.:](?!\d)|(?=\s|$))")  # `제1장. 총칙` 도
_DOTTED = re.compile(rf"{_ARTICLE_NO}\s*[.:]\s+(\S.*)")  # `제1조. 목적`: 점이 있어 `제10조에 따른` 과 헷갈리지 않음
_SUPPLEMENT = re.compile(r"부\s*칙\s*(?:[<(\[〈【（].*|제\s*\d+\s*호.*|\d{4}\s*[.년].*)?")
# 닫는 괄호 뒤가 이 꼴이면 다른 조를 가리키는 문장. `이 · 가` 는 뺌: `제1조(목적)이 규정은` 은 조문
_CITED = re.compile(r"(?:의|에|을|를|은|는|과|와|로|으로|에서|에게|에는|에도|부터|까지)(?=\s|$)|\s*[,，·ㆍ、]|\s*(?:및|또는|내지)\s|\s*제\s*\d+\s*[항호]")
_LEVEL_SENTENCE = re.compile(r"(?:및|또는|내지|의|에|에서)\s|.*(?:다|[.。])$")
_STARTS = re.compile(rf"{_NO}[조장]")
TOC_LEADER = re.compile(r"[.·…‥⋯ㆍ]{3,}\s*\d{1,4}$|…\s*\d{1,4}$")  # 제목과 쪽 번호 사이의 점선
MAX_LEVEL_TITLE = 60
_OPENING = "([【（"
_NAME = re.compile(r"[(\[【（].*|(?![①-⑳\d제]|[가-하][.)]|[-•·※○□]).{1,20}(?<![.다])")  # 괄호로 시작하거나, 항목도 문장도 아닌 짧은 글


@dataclass(frozen=True)
class Heading:
    """`level` 은 편 · 장 · 절 · 관의 자리(`LEVELS`), 조문은 None, 부칙은 -1. `rest` 는 같은 줄에 붙어 있던 본문."""
    title: str
    rest: str = ""
    level: int | None = None


SUPPLEMENT = -1


def find_heading(line: str) -> Heading | None:
    line = line.strip()
    if _SUPPLEMENT.fullmatch(line) and len(line) <= MAX_LEVEL_TITLE:
        return Heading(re.sub(r"^부\s*칙", "부칙", line), level=SUPPLEMENT)
    return _level(line) if _LEVEL.match(line) else _article(line)


def looks_like_heading(line: str) -> bool:
    """줄 맨 앞이 `제N조` · `제N장` 인지. 제목으로 쓰지 못했으면 경고로 셈."""
    return bool(_STARTS.match(line.strip()))


def number_only(line: str) -> bool:
    """`제N조` · `제N장` 만 있는 줄. 이름이 다음 줄에 있음."""
    line = line.strip()
    return bool(_BARE_ARTICLE.fullmatch(line) or _LEVEL.fullmatch(line))


def names_previous(line: str) -> bool:
    """번호만 있는 줄에 이어 붙일 이름인지: 괄호로 시작하거나 짧은 이름."""
    return bool(_NAME.fullmatch(line.strip()))


def join_name(number: str, name: str) -> str:
    """번호 줄과 이름 줄을 하나로. 조문의 이름에 괄호가 없으면 붙임."""
    number, name = number.strip(), name.strip()
    if _LEVEL.fullmatch(number) or name[0] in _OPENING:
        return f"{number} {name}"
    return f"{number}({name})"


def _level(line: str) -> Heading | None:
    found = _LEVEL.match(line)
    inner = _BARE_ARTICLE.search(line, found.end())  # `제1장 총칙 제1조(목적) …` 이 한 줄
    if inner and not _ARTICLE.match(line, inner.start()):
        return None
    name = line[found.end():inner.start() if inner else None].strip()
    if not _is_name(name):
        return None
    branch = f"의{found[3]}" if found[3] else ""
    title = f"제{_digits(found[1])}{found[2]}{branch} {_unspaced(name)}".strip()
    return Heading(title, line[inner.start():] if inner else "", LEVELS.index(found[2]))


def _article(line: str) -> Heading | None:
    if found := _ARTICLE.match(line):
        rest = line[found.end():]
        if _CITED.match(rest):
            return None
        name, title = _article_no(found), " ".join(found[3].split())
        return Heading(f"{name}({_unspaced(title)})", rest.strip())
    if (found := _DOTTED.fullmatch(line)) and _is_name(found[3]):
        return Heading(f"{_article_no(found)}({_unspaced(found[3])})")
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
