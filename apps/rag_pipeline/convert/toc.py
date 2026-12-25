"""차례(목차)로 볼 줄을 가림. 실으면 같은 조문이 한 번 더 생기고, 잘못 가리면 본문이 사라지므로 근거가 있을 때만 뺌."""
import re
from collections.abc import Iterator

from rag_pipeline.convert.blocks import Block
from rag_pipeline.convert.headings import Heading, heading_of, looks_like_heading

LEADER = re.compile(r"(?:(?<![.·…‥⋯ㆍ])[.·…‥⋯ㆍ]{3,}+|(?<!…)…++)\s*+(\d{1,4})$")  # 제목과 쪽 번호 사이의 점선
_GAP = re.compile(r"(?:(?<!\s)\s{3,}+|\t[^\S\t]*+)(\d{1,4})$")  # 점선 없이 벌려 쓴 꼴은 장 · 조로 시작하는 줄에만
_TITLE = re.compile(r"[<\[【]?\s*(?:목\s*차|차\s*례)\s*[>\]】]?")
_NUMBERING = re.compile(r"^\s*(?:[ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩIVX]+|\d+)\s*[.)]")
MIN_RUN = 3  # 이만큼 이어져야 차례
NEAR_TITLE = 3  # `목차` 제목이나 앞의 차례 줄에서 이만큼 안이면 이어진 것(두 줄에 걸친 제목이 끼는 일이 있음)


def toc_lines(lines: list[Block]) -> set[int]:
    """차례로 볼 줄의 자리: 원본이 밝힌 것, 쪽 번호로 끝나는 줄의 묶음, 뒤에 다시 나오는 제목만의 묶음."""
    skipped = {i for i, block in enumerate(lines) if block.toc}
    titles = {i for i, block in enumerate(lines) if _TITLE.fullmatch(block.text)}
    pages = [(i, page) for i, block in enumerate(lines) if (page := _page(block)) is not None]
    under = set(titles)  # `목차` 제목에서 이어지는 자리
    last = {name: i for i, block in enumerate(lines) if block.is_line for name in _names(block)}
    for run in _runs(pages):
        follows = any(run[0][0] - i in range(1, NEAR_TITLE + 1) for i in under)
        if follows or _come_again(run, lines, last):
            skipped.update(i for i, _ in run)
        if follows:
            under.add(run[-1][0])
    skipped |= _repeated_titles([(i, found) for i, block in enumerate(lines) if i not in skipped and (found := heading_of(block))])
    return skipped | {i for i in titles if skipped & set(range(i + 1, i + 1 + NEAR_TITLE))}


def _page(block: Block) -> int | None:
    """줄 끝의 쪽 번호. 표와 표에서 푼 글은 보지 않음."""
    if not block.is_line:
        return None
    found = LEADER.search(block.text)
    if not found and looks_like_heading(block.text):
        found = _GAP.search(block.text)
    return int(found[1]) if found else None


def _counts_up(run: list[tuple[int, int]]) -> bool:
    pages = [page for _, page in run]
    return len(run) >= MIN_RUN and pages == sorted(pages)


def _come_again(run: list[tuple[int, int]], lines: list[Block], last: dict[str, int]) -> bool:
    """줄마다의 이름이 반 넘게 뒤에 다시 나오는지. `사원 …… 90` · `과장 …… 120` 처럼 늘기만 하는 금액 줄은 다시 나오지 않음."""
    if not _counts_up(run):
        return False
    names = [_plain_name(LEADER.sub("", _GAP.sub("", lines[i].text))) for i, _ in run]
    return sum(last.get(name, 0) > run[-1][0] for name in names) * 2 > len(run)


def _names(block: Block) -> set[str]:
    """줄 전체와, 본문이 붙은 조문이면 제목만도."""
    heading = heading_of(block)
    return {_plain_name(block.text), _plain_name(heading.title if heading else "")} - {""}


def _plain_name(text: str) -> str:
    """기호와 앞 번호를 뺀 이름. 차례와 본문은 점 · 괄호를 달리 쓰기도 함."""
    return re.sub(r"\W", "", _NUMBERING.sub("", text, count=1))


def _repeated_titles(found: list[tuple[int, Heading]]) -> set[int]:
    named = [(i, re.sub(r"\W", "", heading.title), heading.rest) for i, heading in found]  # 차례는 `제1조. 목적`, 본문은 `제1조(목적)` 인 문서가 있음
    last = {title: i for i, title, _ in named}
    runs = _runs([(i, title) for i, title, rest in named if not rest])
    return {i for run in runs if len(run) >= MIN_RUN and all(last[title] > run[-1][0] for _, title in run) for i, _ in run}


def _runs[T](items: list[tuple[int, T]]) -> Iterator[list[tuple[int, T]]]:
    """이웃한 자리끼리의 묶음."""
    run: list[tuple[int, T]] = []
    for item in items:
        if run and item[0] != run[-1][0] + 1:
            yield run
            run = []
        run.append(item)
    if run:
        yield run
