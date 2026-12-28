"""급여를 찾는 쪽이 함께 쓰는 낱말과 꼴: 특정 사람의 급여를 찾는 `salary` · `salary_table` 과, 그 밖에 급여로 보이는 것을 찾는 `salary_left`.

가리는 쪽은 확실한 것만, 남은 것을 보는 쪽은 넓게 잡으므로 같은 것에 두 꼴이 있음(`PAY` · `LABEL_PAY` 와 `WIDE_PAY` 등).
업로드한 글이 그대로 지나므로 되짚는 꼴(이어진 `\\s*` 등)을 쓰지 않음.
"""
import re
from collections.abc import Iterable, Iterator

# --- 급여 낱말 ---
_CORE = "연봉|월급|기본급|상여|임금|성과급|인센티브|퇴직금|봉급"
_REWARD = "(?<!유지)(?<!하자)(?<!개)보수(?!교육|공사)"
PAY_WORDS = f"급여|{_CORE}"
PAY = re.compile(PAY_WORDS)  # 문장
LABEL_PAY = re.compile(rf"{PAY_WORDS}|수당|(?:수령|지급)(?:금?액|총액)|총지급|시급(?!성)|일급|주급|{_REWARD}|salary")  # 표의 이름표
WIDE_PAY = re.compile(
    rf"급여(?!부|건)|{_CORE}|수당|{_REWARD}|수령(?:액|금)|실수령|지급액|지급총액|시급(?!성|한|히)|일급|주급|인건비|호봉|세전|세후|처우|시간[당급]|월액|밴드"
    r"|年俸|月給|俸給|給與|賃金|salary|payroll|wage|compensation|(?<![a-z])pay(?![a-z])", re.I)

# --- 금액. 숫자는 이어진 것을 한 번에 지나감(되짚거나 가운데에서 다시 찾지 않음) ---
UNITS = "십백천만억"
_DIGITS = "일이삼사오육칠팔구"
WON = re.compile(rf"\d[\d,]*+(?:\.\d++(?!\.\d))?(?:\s*+(?:[{UNITS}]++\s*+\d[\d,]*+(?:\.\d++)?\s*+)*+[{UNITS}]*+\s*+(원))?")  # 문장. `원` 까지 맞은 것만 금액. `1억 2,000만 원` 도 하나. 점이 이어지면(`1.25.3만 원`) 마지막 둘이 금액
THOUSANDS = re.compile(r"\d,\d{3}(?!\d)")
# 표의 칸. 앞의 것(날짜 · 등급 · 작은 수 + 단위)은 금액이 아님
CELL_FIGURE = re.compile(
    r"(?P<other>(?:19|20)\d\d(?:\s*년|\s*[-./]\s*\d{1,2}(?:\s*[-./]\s*\d{1,2})?(?![\d,]))|[A-Za-z]-?\d{1,2}(?![\d,.])"
    r"|(?<!\d)\d{1,3}(?:\.\d+)?\s*(?:[일월%년회차]|호봉|명|개월|시간|등급|급(?!여)))"
    rf"|\d[\d,]*+(?:\.\d++)?(?:\s*+[{UNITS}]++)?(?P<won>\s*+원)?")
# 넓게: 뒤의 단위로 금액인지 정함(`is_amount`). 날짜 · 조문 · 문서 번호는 금액이 아님
_WIDE_FIGURE = re.compile(
    r"(?P<other>(?<!\d)(?:19|20)\d\d\s*(?:년|[-./]\s*\d{1,2}(?!\d)(?:\s*[-./]\s*\d{1,2}(?!\d))?)|제\s*\d++\s*(?:조|호|항|차|회)|(?<![A-Za-z_-])[A-Za-z][A-Za-z_-]*-\d++(?:/\d++)*)"
    rf"|(?P<number>\d[\d,.]*+)\s*+(?:(?P<money>[{UNITS}]++(?!\s*(?:명|건|개))(?:\s*원)?|원)"
    r"|(?P<count>[십백천만억]|%|퍼센트|일(?!\s*금)|시간|분|개월|명|인|건|개|호|조|항|점|회|년|차|쪽|자|평|㎡|km|kg|m|세(?!전|후)))?"
    rf"|(?P<spelled>(?:[{_DIGITS}]\s?[{UNITS}]++\s?)++원?)", re.I)
_YEAR = re.compile(r"19[5-9]\d|20[0-3]\d")
_CLEAR_MONEY = re.compile(rf",\d{{3}}(?!\d)|[{_DIGITS}]")  # 단위가 없어도 금액: 천 단위 쉼표, 한글로 적은 수


def has_amount(text: str) -> bool:
    """급여 낱말 곁에서 금액으로 볼 수."""
    return any(map(_is_amount, _WIDE_FIGURE.finditer(text)))


def amount_spans(line: str) -> set[tuple[int, int]]:
    """금액으로 볼 수의 자리. 적힌 대로와, 벌어진 글자를 붙인 것 둘 다."""
    gaps = [i for m in _APART.finditer(line) for i in range(*m.span()) if line[i].isspace()]
    at = sorted(set(range(len(line))).difference(gaps))
    closed = ((at[m.start()], at[m.end() - 1] + 1) for m in _WIDE_FIGURE.finditer(closed_up(line)) if _is_amount(m)) if gaps else ()
    spans = {*(m.span() for m in _WIDE_FIGURE.finditer(line) if _is_amount(m)), *closed}
    return {(start, start + len(line[start:end].rstrip())) for start, end in spans}


def joined(spans: Iterable[tuple[int, int]]) -> list[tuple[int, int]]:
    """겹친 자리는 하나로, 앞에서부터."""
    merged: list[tuple[int, int]] = []
    for start, end in sorted(spans):
        if merged and start < merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged


def has_money(text: str) -> bool:
    """급여 낱말이 없어도 금액이 분명한 것: 단위가 금액이거나 천 단위 쉼표가 있음."""
    amounts = filter(_is_amount, _WIDE_FIGURE.finditer(text))
    return any(m["money"] or _CLEAR_MONEY.search(m[0]) for m in amounts)


def _is_amount(figure: re.Match) -> bool:
    """단위가 금액이거나, 단위 없이 세 자리가 넘는 수(`370`). 한글로 적은 수는 `원` 이 붙었거나 두 마디가 넘을 때."""
    if spelled := figure["spelled"]:
        return spelled.endswith("원") or sum(ch in _DIGITS for ch in spelled) > 1
    if figure["number"] is None or figure["count"]:
        return False
    number = figure["number"].rstrip(".,")
    if figure["money"]:
        return figure["money"] != "원" or len(number) > 1
    whole, *decimals = number.split(".")  # 점이 둘이면 날짜나 절의 번호
    is_date = len(decimals) > 1 or _YEAR.fullmatch(number) is not None
    return not is_date and sum(map(str.isdigit, whole)) > 2


# --- 부르는 말 · 문장 ---
HONORIFIC = re.compile(r"[가-힣A-Za-z]\s?(?:씨|님)(?:(?![가-힣])|(?=[의은는이가을를께도와과]))|사번")  # 뒤에 조사는 됨, "씨앗"은 아님
NAMED_HONORIFIC = re.compile(r"(?<![가-힣])[가-힣]{2,4}\s?(?:씨|님|귀하)(?:(?![가-힣])|(?=[의은는이가을를께도와과에]))")  # 이름만 한 길이의 말 뒤
_SENTENCE_GAP = re.compile(r"(?<=[.!?])\s+")
_APART = re.compile(r"(?<!\S)\S(?:[^\S\n]++\S(?!\S))+")  # 한 글자씩 떨어진 말


def sentences(line: str) -> Iterator[tuple[int, str]]:
    """(시작하는 자리, 문장)."""
    start = 0
    for gap in _SENTENCE_GAP.finditer(line):
        yield start, line[start:gap.start()]
        start = gap.end()
    yield start, line[start:]


def closed_up(line: str) -> str:
    """서식의 벌어진 글자를 붙임: `기 본 급  3 , 4 0 0` → `기본급3,400`. 판정할 때만 씀."""
    return _APART.sub(lambda m: "".join(m[0].split()), line)
