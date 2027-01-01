"""급여를 찾을 때 보는 낱말과 금액의 꼴. 판정은 `salary` · `salary_table`.

업로드한 글이 그대로 지나므로 되짚는 꼴(이어진 `\\s*` 등)을 쓰지 않음.
"""
import re
from collections.abc import Iterator

from rag_shared.set_apart import closed_up, places_closed_up

PARTICLES = "의|은|는|이|가|을|를|도|와|과|께서|께|에게|에서|에|으로|로|만|부터|까지|이며|이고|이나|이다|인|입니다|보다|처럼|한테|이랑|랑"
_WORD_END = f"(?:{PARTICLES})?(?![가-힣])"  # 낱말이 끝나거나 조사가 옴: 띄어 쓴 `인상` 의 `인` 은 단위가 아님

# --- 급여를 말하는 낱말 ---
_CORE = "연봉|월급|기본급|상여|임금|성과급|인센티브|퇴직금|봉급"
_REWARD = "(?<!유지)(?<!하자)(?<!개)보수(?!교육|공사|공단)"
PAY_WORDS = f"급여|{_CORE}"
_NOT_PAY = "비과세|부|건|팀|일|시스템|에서 공제"  # `급여팀` · `급여 건`. `급여 일부` 는 급여
OF_A_GRADE = "급(?!여)"  # 직함 바로 뒤의 급: `팀장급`. `팀장 급여` 는 아님
PAY = re.compile(  # 급여 낱말
    rf"급여(?!(?:{_NOT_PAY})|\s+(?:{_NOT_PAY}){_WORD_END})|{_CORE}|인센|퇴직위로금|실수령|실지급|차인지급|호봉|수당|통상임금|시급(?!성|한|히)|일급|주급|보너스|스톡옵션|처우|사이닝|{_REWARD}"
    r"|年俸|月給|俸給|給與|賃金|salary|payroll|wage|(?:base|net|gross)[_ ]?pay|\bbase\b|bonus|sign-on|compensation|(?<![A-Za-z])RSU(?![A-Za-z])", re.I)
WEAK_PAY = re.compile(r"계약금액|받기로|받았다고|받고|지급액|수령액|패키지|입금|불렀|합격|채용|입사|재계약|이직")  # 급여일 수도 있는 말
YEARLY = re.compile(r"(?<![\d가-힣])(?:연간|월간|매[월년달]|연|월)\s?(?:[약총금]\s?)?[$£€]?$")  # 금액 바로 앞의 연 · 월. `3월 350` 의 월은 달
PAID = re.compile(r"(?<![\d가-힣])(?:연간|월간|매[월년달]|연|월)\s?(?:[약총금]\s?)?\d[\d,.]*+\s?[십백천만억원]")  # `월 412만 원`
PERSONAL = re.compile(r"급여\s?명세|연봉\s?(?:계약|통지)|처우\s?(?:안내|제안)|오퍼\s?레터|offer\s?(?:letter|summary)|근로\s?계약서", re.I)  # 한 사람에게 주는 문서
RULE = re.compile("한도|이하|미만|초과|최대|상한|하한|예산|구매|평균|최저임금")  # 기준을 말하는 것
# 한 회사에 한 사람뿐인 직책은 이름이 없어도 사람(2026-12-29 사용자). 팀장 · 실장은 부서 이름이 앞에 있을 때만. 그 사람이 승인하는 일은 아님
# shortcut: 회사가 이 목록에 더하는 자리는 없음(`person_titles` 는 이름 뒤의 직함), 놓치는 직책이 나오면 설정으로
ONLY_ONE = re.compile(
    rf"(?:(?<![A-Za-z])C[ETOFIPM]O(?![A-Za-z])|최고[가-힣]{{0,4}}책임자|대표이사|감사위원장|사내\s?변호사|법인장|(?:상근\s?|(?<![가-힣]))감사(?=의?\s(?:{PAY_WORDS}|보수))"
    rf"|(?<![가-힣])(?!소속|해당|각)[가-힣]{{2,6}}(?:팀|본부|실|부서)장(?![가-힣]*\s?(?:이상|이하)|\s?{OF_A_GRADE}))(?![이가의는은]?\s?(?:승인|결재|전결|재가|결정|정하|정한))")
SOME_ROLES = re.compile(r"(?:지점|센터|공장)장")  # 한 회사에 여럿일 수도 있는 직책: 표가 아니라 문장에서만
LABEL_PAY = re.compile(rf"{PAY_WORDS}|수당|(?:수령|지급)(?:금?액|총액)|총지급|시급(?!성)|일급|주급|{_REWARD}|salary")  # 표의 이름표

# --- 금액. 숫자는 이어진 것을 한 번에 지나감(되짚거나 가운데에서 다시 찾지 않음) ---
UNITS = "십백천만억"
_DIGITS = "일이삼사오육칠팔구"
_NOT_HEADS = rf"(?!(?:명|건|개)|\s+(?:명|건|개){_WORD_END})"  # `5,200만 명`. `5,200만 개인별` 은 금액
_COUNT = r"(?:%|퍼센트|일(?!\s*금)|시간|분|개월|명|인(?!데|\s?(?:점|것|경우))|건|개|호|조|항|점|회|년|차|쪽|자|평|㎡|km|kg|m|세(?!전|후))"
# 뒤의 단위로 금액인지 정함(`_is_amount`). `1억 2,000만 원` 은 하나. 날짜 · 조문 · 문서 번호는 금액이 아님
_FIGURE = re.compile(
    r"(?P<other>(?<!\d)(?:19|20)\d\d\s*(?:년|[-./]\s*\d{1,2}(?!\d)(?:\s*[-./]\s*\d{1,2}(?!\d))?)|제\s*\d++\s*(?:조|호|항|차|회)|(?<![A-Za-z_-])[A-Za-z][A-Za-z_-]*-\d++(?:/\d++)*)"
    rf"|(?P<number>\d[\d,.]*+)(?:\s*+(?P<money>[{UNITS}]++{_NOT_HEADS}(?:\s*+\d[\d,]*+\s*+[{UNITS}]++{_NOT_HEADS})*+(?:\s*원)?|원)"
    rf"|(?P<count>\s*+[{UNITS}]|{_COUNT}|\s++{_COUNT}{_WORD_END}))?"
    rf"|(?P<spelled>(?:[{_DIGITS}]\s?[{UNITS}]++\s?)++원?)", re.I)
_YEAR = re.compile(r"19[5-9]\d|20[0-3]\d")
_CLEAR = re.compile(rf"[원{UNITS}]|,\d{{3}}(?!\d)")  # 단위나 천 단위 쉼표


def is_clear_amount(amount: str) -> bool:
    """급여를 말하는 글이 곁에 없어도 금액인 것."""
    return _CLEAR.search(amount) is not None


def amount_spans(line: str) -> set[tuple[int, int]]:
    """금액으로 볼 수의 자리. 적힌 대로와, 벌어진 글자를 붙인 것 둘 다(겹치면 긴 것)."""
    at = places_closed_up(line)
    closed = ((at[m.start()], at[m.end() - 1] + 1) for m in _FIGURE.finditer(closed_up(line)) if _is_amount(m)) if at else ()
    spans = {*(m.span() for m in _FIGURE.finditer(line) if _is_amount(m)), *closed}
    merged: list[tuple[int, int]] = []
    for start, end in sorted((start, start + len(line[start:end].rstrip())) for start, end in spans):
        if merged and start < merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return set(merged)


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
NAMED_HONORIFIC = re.compile(r"(?<![가-힣])([가-힣]{2,4})\s?(?:씨|님|귀하)(?:(?![가-힣])|(?=[의은는이가을를께도와과에]))")  # 이름만 한 길이의 말 뒤
_SENTENCE_GAP = re.compile(r"(?<=[.!?])\s+")


def sentences(line: str) -> Iterator[tuple[int, str]]:
    """(시작하는 자리, 문장)."""
    start = 0
    for gap in _SENTENCE_GAP.finditer(line):
        yield start, line[start:gap.start()]
        start = gap.end()
    yield start, line[start:]
