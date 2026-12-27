"""가린 뒤에도 급여로 보이는 금액이 남았는지. 급여 낱말이 있으면 누구의 것인지 묻지 않음: 하나라도 있으면 사람이 본 뒤에 게시함.

특정 사람의 급여는 글의 모양으로 다 찾을 수 없어(`salary.py` 는 확실한 것만 가림) 여기서는 넓고 단순하게 봄. 직급별 기준표도 듦.
같은 절(위 제목과 문서 제목까지)에 급여 낱말이 있으면 표와 짧은 줄의 금액은 모두, 긴 글은 낱말이 같은 문장이나 바로 앞뒤 문장에 있을 때.
급여 낱말이 없어도 틀림없는 사람의 이름과 분명한 금액이 한 문장 · 한 줄 · 이름표가 있는 표에 있으면 듦.
"""
import re
from collections.abc import Iterator, Sequence
from operator import and_

from rag_shared.person_names import has_a_bare_name, is_about_a_person, is_clear_name
from rag_shared.salary_table import PAY_WORDS, is_person_label

_PAY = re.compile(
    rf"(?:{PAY_WORDS.replace('급여', '급여(?!부|건)')})|수당|(?<!유지)(?<!하자)(?<!개)보수(?!교육|공사)|수령(?:액|금)|실수령|지급액|지급총액|시급(?!성|한|히)|일급|주급|인건비|호봉|세전|세후|처우|시간[당급]|월액|밴드"
    r"|(?<![가-힣])(?:급\s+여|연\s+봉|월\s+급|임\s+금|상\s+여|보\s+수)(?![가-힣])|年俸|月給|俸給|給與|賃金|salary|payroll|wage|compensation|(?<![a-z])pay(?![a-z])", re.I)
_DIGIT, _UNIT = "일이삼사오육칠팔구", "십백천만억"
# 수는 이어진 것을 한 번에 읽고(되짚지 않음) 뒤의 단위로 금액인지 정함. 날짜 · 조문 · 문서 번호는 금액이 아님
_FIGURE = re.compile(
    r"(?P<other>(?<!\d)(?:19|20)\d\d\s*(?:년|[-./]\s*\d{1,2}(?!\d)(?:\s*[-./]\s*\d{1,2}(?!\d))?)|제\s*\d++\s*(?:조|호|항|차|회)|(?<![A-Za-z_-])[A-Za-z][A-Za-z_-]*-\d++(?:/\d++)*)"
    rf"|(?P<number>\d[\d,.]*+)\s*+(?:(?P<money>[{_UNIT}]++(?!\s*(?:명|건|개))(?:\s*원)?|원)"
    r"|(?P<count>[십백천만억]|%|퍼센트|일(?!\s*금)|시간|분|개월|명|인|건|개|호|조|항|점|회|년|차|쪽|자|평|㎡|km|kg|m|세(?!전|후)))?"
    rf"|(?P<spelled>(?:[{_DIGIT}]\s?[{_UNIT}]++\s?)++원?)", re.I)
_CLEAR_MONEY = re.compile(rf",\d{{3}}(?!\d)|[{_DIGIT}]")  # 단위가 없어도 금액: 천 단위 쉼표, 한글로 적은 수
_YEAR = re.compile(r"19[5-9]\d|20[0-3]\d")
_IN_UNITS = re.compile(rf"단위\s*[:：]?\s*[{_UNIT}]*\s*원")  # `단위: 백만원` 이면 두 자리 수도 금액
_TWO_DIGITS = re.compile(r"(?<!\d)\d{2,}(?!\d)")
_CELL_END = re.compile(r"[|\t]|</t[dhr]>")
_SHORT = 50  # 이보다 짧은 줄이나 칸은 글이 아니라 서식의 값
_NEAR = 100  # 이보다 짧은 문장은 앞뒤 문장에 이어 읽음
_HEADING = re.compile(r"(#+)\s")
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")


def pay_left(title: str, masked: str) -> int:
    """급여로 보이는 금액이 남은 절의 수. 제목에 금액이 있으면 하나로 셈."""
    is_titled = _PAY.search(title) is not None
    count = int(is_titled and _has_amount(title))
    carried = False  # 바로 앞 절이 급여를 말하고 금액 없이 끝남: `연봉 현황` 아래의 `인사팀`
    for headings, lines in _sections(masked):
        named = is_titled or any(map(_PAY.search, headings))
        shown = _shows_pay([*headings[-1:], *lines], named or carried) or _shows_a_persons_money(lines)
        count += shown
        is_intro = not shown and all(len(line) <= _SHORT for line in lines)
        carried = is_intro and any(_PAY.search(line) and not line.rstrip(" .").endswith("다") for line in (*headings, *lines))
    return count


def _sections(text: str) -> Iterator[tuple[list[str], list[str]]]:
    """(이 절의 제목과 그 위의 제목들, 줄들)."""
    above: list[tuple[int, str]] = []
    lines: list[str] = []
    for line in text.split("\n"):
        if m := _HEADING.match(line):
            yield [heading for _, heading in above], lines
            above = [*((level, heading) for level, heading in above if level < len(m[1])), (len(m[1]), line)]
            lines = []
        elif line.strip():
            lines.append(line)
    yield [heading for _, heading in above], lines


def _shows_pay(lines: Sequence[str], is_named: bool) -> bool:
    if not is_named and not any(map(_PAY.search, lines)):
        return False
    pieces = [piece for line in lines for piece in _CELL_END.split(line)]
    if _has_small_amounts(lines) or any(len(piece) <= _SHORT and _has_amount(piece) for piece in pieces):
        return True
    return _is_said([sentence for piece in pieces for sentence in _SENTENCE_END.split(piece)], is_named)


def _shows_a_persons_money(lines: Sequence[str]) -> bool:
    rows = [_CELL_END.split(line) for line in lines if _CELL_END.search(line)]
    cells = [cell for row in rows for cell in row]
    if any(map(is_person_label, cells)) and any(map(_has_money, cells)):
        return True
    if any(any(map(_has_money, row)) and any(is_clear_name(cell.strip(" *"), cell.strip(" *")) for cell in row) for row in rows):
        return True
    sentences = [sentence for line in lines for sentence in _SENTENCE_END.split(line) if _has_money(sentence)]
    return any(map(is_about_a_person, sentences)) or any(has_a_bare_name(sentence) for sentence in sentences if len(sentence) <= _NEAR)


def _is_said(sentences: Sequence[str], is_named: bool) -> bool:
    """금액이 든 문장이나 그 앞뒤 문장에 급여 낱말이 있는지."""
    with_pay = [is_named or _PAY.search(sentence) is not None for sentence in sentences]
    with_amount = [_has_amount(sentence) for sentence in sentences]
    if any(map(and_, with_pay, with_amount)):
        return True
    alone = [amount and len(sentence) <= _NEAR for amount, sentence in zip(with_amount, sentences)]
    return any(map(and_, with_pay, alone[1:])) or any(map(and_, with_pay[1:], alone))


def _has_small_amounts(lines: Sequence[str]) -> bool:
    return any(map(_IN_UNITS.search, lines)) and any(map(_TWO_DIGITS.search, lines))


def _has_amount(text: str) -> bool:
    return any(map(_is_amount, _FIGURE.finditer(text)))


def _is_amount(figure: re.Match) -> bool:
    """단위가 금액이거나, 단위 없이 세 자리가 넘는 수(`370`). 한글로 적은 수는 `원` 이 붙었거나 두 마디가 넘을 때."""
    if spelled := figure["spelled"]:
        return spelled.endswith("원") or sum(ch in _DIGIT for ch in spelled) > 1
    if figure["number"] is None or figure["count"]:
        return False
    number = figure["number"].rstrip(".,")
    if figure["money"]:
        return figure["money"] != "원" or len(number) > 1
    whole, *decimals = number.split(".")  # 점이 둘이면 날짜나 절의 번호
    is_date = len(decimals) > 1 or _YEAR.fullmatch(number) is not None
    return not is_date and sum(map(str.isdigit, whole)) > 2


def _has_money(text: str) -> bool:
    """급여 낱말이 없어도 금액이 분명한 것: 단위가 금액이거나 천 단위 쉼표가 있음."""
    amounts = filter(_is_amount, _FIGURE.finditer(text))
    return any(m["money"] or _CLEAR_MONEY.search(m[0]) for m in amounts)
