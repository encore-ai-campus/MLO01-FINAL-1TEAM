"""급여를 찾을 때 보는 낱말과 금액의 꼴. 판정은 `salary` · `salary_table`.

업로드한 글이 그대로 지나므로 되짚는 꼴(이어진 `\\s*` 등)을 쓰지 않음.
"""
import re
from collections.abc import Iterator

from rag_shared.set_apart import APART, closed_up

# --- 급여를 말하는 낱말 ---
_CORE = r"연봉|월급|기본급|상여|임금|성과급|인센티브|퇴직금|봉급|연차(?:\s?휴가)?\s?보상금"
_REWARD = "(?<!유지)(?<!하자)(?<!개)보수(?!교육|공사|공단)"
PAY_WORDS = f"급여|{_CORE}"
PAY = re.compile(  # 급여 낱말
    rf"급여(?!\s*(?:비과세|부|건|팀|일|시스템|에서 공제))|{_CORE}|인센|퇴직위로금|실수령|실지급|차인지급|호봉|수당|통상임금|시급(?!성|한|히)|일급|주급|보너스|스톡옵션|처우|사이닝|{_REWARD}"
    r"|年俸|月給|俸給|給與|賃金|salary|payroll|wage|(?:base|net|gross)[_ ]?pay|\bbase\b|bonus|sign-on|compensation|(?<![A-Za-z])RSU(?![A-Za-z])", re.I)
WEAK_PAY = re.compile(r"계약금액|받기로|받았다고|받고|지급액|수령액|패키지|입금|불렀|합격|채용|입사|재계약|이직")  # 급여일 수도 있는 말
YEARLY = re.compile(r"(?<![\d가-힣])(?:연간|월간|매[월년달]|연|월)\s?(?:[약총금]\s?)?[$£€]?$")  # 금액 바로 앞의 연 · 월. `3월 350` 의 월은 달
PAID = re.compile(r"(?<![\d가-힣])(?:연간|월간|매[월년달]|연|월)\s?(?:[약총금]\s?)?\d[\d,.]*+\s?[십백천만억원]")  # `월 412만 원`
PERSONAL = re.compile(r"급여\s?명세|연봉\s?(?:계약|통지)|처우\s?(?:안내|제안)|오퍼\s?레터|offer\s?(?:letter|summary)|근로\s?계약서", re.I)  # 한 사람에게 주는 문서
_SETTLED = r"(?:연봉|급여|보수|임금|처우)\s?(?:(?:확정|조정|협의)\s?){0,2}"
NOTICE = re.compile(rf"{_SETTLED}(?:결과\s?)?(?:통지|통보|안내|명단)|{_SETTLED}결과")  # 한 사람에게 주는 문서의 이름. 규정의 `제9조(처우 통보)` 와 같아 제목과 첫 줄에서만
FORM = re.compile(r"(?:연봉|급여|보수|임금|처우|상여금?|성과급)[^\n]{0,8}(?:신청서|요청서)|이의\s?신청서|소명서")  # 작성한 사람이 급여의 주인인 서식
RULE = re.compile(  # 규정 · 구매의 말
    r"한도|이하|미만|초과|최대|상한|하한|예산|견적|구매|발주|매출|자본금|단가|대금|비용|경비|지원금|포인트|식대|숙박|교통|교재|경조|축하금|보증금|과태료|벌금|수수료|전결|품의|임대|주차|상금|공모|공사|도입비|용역비"
    r"|세금계산서|위약|평균|중위|초임|업계|시장|최저임금|공제|총액|기준소득|성금|출장|자산|참가비|리스|1인당|자격|이내|워크숍|장비 가격|품목|넘겨 줄 수 없|보조비")
# 한 회사에 한 사람뿐인 직책은 이름이 없어도 사람(2026-12-29 사용자). 팀장 · 실장은 부서 이름이 앞에 있을 때만. 그 사람이 승인하는 일은 아님
# shortcut: 회사가 이 목록에 더하는 자리는 없음(`person_titles` 는 이름 뒤의 직함), 놓치는 직책이 나오면 설정으로
_NOT_APPROVING = r"(?![이가의는은]?\s?(?:승인|결재|전결|재가|결정|정하|정한))"
_NO_GRADE = r"(?![가-힣]*\s?(?:이상|이하|급(?!여)))"  # `팀장급` · `부사장 이상`
ONLY_ONE = re.compile(
    rf"(?:(?<![A-Za-z])C[ETOFIPM]O(?![A-Za-z])|최고[가-힣]{{0,4}}책임자|대표이사|감사위원장|사내\s?변호사|법인장|(?:상근\s?|(?<![가-힣])(?<!내부 )(?<!외부 )(?<!자체 ))감사(?=의?\s(?:{PAY_WORDS}|보수))"
    rf"|(?<![가-힣])(?!소속|해당|각)[가-힣]{{2,6}}(?:팀|본부|실|부서)장{_NO_GRADE}){_NOT_APPROVING}")
SOME_ROLES = re.compile(rf"(?:(?:지점|센터|공장|부사|지사|연구소)장|(?:사내|당사)의?\s?(?:변호사|회계사|노무사|변리사|세무사)){_NO_GRADE}{_NOT_APPROVING}")  # 한 회사에 여럿일 수도 있는 직책: 표가 아니라 문장에서만
LABEL_PAY = re.compile(rf"{PAY_WORDS}|수당|(?:수령|지급)(?:금?액|총액)|총지급|시급(?!성)|일급|주급|{_REWARD}|salary")  # 표의 이름표

# --- 금액. 숫자는 이어진 것을 한 번에 지나감(되짚거나 가운데에서 다시 찾지 않음) ---
UNITS = "십백천만억"
_DIGITS = "일이삼사오육칠팔구"
# 뒤의 단위로 금액인지 정함(`_is_amount`). `1억 2,000만 원` 은 하나. 날짜 · 조문 · 문서 번호는 금액이 아님
_FIGURE = re.compile(
    r"(?P<other>(?<!\d)(?:19|20)\d\d\s*(?:년|[-./]\s*\d{1,2}(?!\d)(?:\s*[-./]\s*\d{1,2}(?!\d))?)|제\s*\d++\s*(?:조|호|항|차|회)|(?<![A-Za-z_-])[A-Za-z][A-Za-z_-]*-\d++(?:/\d++)*)"
    rf"|(?P<number>\d[\d,.]*+)\s*+(?:(?P<money>[{UNITS}]++(?!\s*(?:명|건|개))(?:\s*+\d[\d,]*+\s*+[{UNITS}]++(?!\s*(?:명|건|개)))*+(?:\s*원)?|원)"
    r"|(?P<count>[십백천만억]|%|퍼센트|일(?!\s*금)|시간|분|개월|명|인(?!데|\s?(?:점|것|경우))|건|개|호|조|항|점|회|년|차|쪽|자|평|㎡|km|kg|m|세(?!전|후)))?"
    rf"|(?P<spelled>(?:[{_DIGITS}]\s?[{UNITS}]++\s?)++원?)", re.I)
_YEAR = re.compile(r"19[5-9]\d|20[0-3]\d")
_CLEAR = re.compile(rf"[원{UNITS}]|,\d{{3}}(?!\d)")  # 단위나 천 단위 쉼표


def is_clear_amount(amount: str) -> bool:
    """급여를 말하는 글이 곁에 없어도 금액인 것."""
    return _CLEAR.search(amount) is not None


def amount_spans(line: str) -> set[tuple[int, int]]:
    """금액으로 볼 수의 자리. 적힌 대로와, 벌어진 글자를 붙인 것 둘 다(겹치면 긴 것)."""
    gaps = [i for m in APART.finditer(line) for i in range(*m.span()) if line[i].isspace()]
    at = sorted(set(range(len(line))).difference(gaps)) if gaps else []
    closed = ((at[m.start()], at[m.end() - 1] + 1) for m in _FIGURE.finditer(closed_up(line)) if _is_amount(m)) if gaps else ()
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
