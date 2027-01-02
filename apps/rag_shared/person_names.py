"""글과 표의 칸에서 사람을 이름으로 가리키는 자리를 찾음. 이름인지의 판정은 이 파일 한 곳이고 급여 가리기와 용어 후보가 같이 씀."""
import re
import unicodedata
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator
from enum import IntEnum
from functools import lru_cache
from typing import NamedTuple

from rag_shared.salary_words import HONORIFIC, NAMED_HONORIFIC, OF_A_GRADE, PARTICLES, PAY, PAY_WORDS, sentences

TITLES = "사원|주임|대리|과장|차장|부장|팀장|실장|본부장|이사|상무|전무|사장|대표|선임|책임|수석"
# ponytail: 직함 앞이 이름인지는 말 목록으로만 거름. 기준표가 이 목록 밖의 말을 쓰면 잘못 가림 → 사례가 나오면 목록에 더함
NOT_NAMES = frozenset([
    *"모든 각 해당 전체 일반 신입 정규 소속 담당 기존 경력 직급 동일 상위 하위".split(),
    *TITLES.split("|"), *"급여 연봉 월급 기본급 상여 상한 하한 기준 평균 최저 최고 초임 직책별 직급별 직위별".split()])  # 급여 기준표의 말(15차 1절 1번)
# 직함 + 공백 + 이름(2026-12-27 사용자: 특정 사람의 연봉은 어느 문서에도 남으면 안 됨). 이름은 성씨로 시작하는 2 ~ 3자, 뒤에 조사는 됨
SURNAMES = ("김이박최정강조윤장임한오서신권황안송류전홍고문양손배백허유남심노하곽성차주우구민진지엄채원천방공현함변염여추도소석선설마길"
             "연위표명기반왕금옥육인맹제모나라탁국어은편용")
LONG_SURNAMES = "남궁|황보|제갈|선우|독고|사공|서문"
_SURNAME = rf"(?:{LONG_SURNAMES}|[{SURNAMES}])"
_PARTICLE = "(?:[의은는이가을를께도와과]|에게|께서)"
# 성씨 글자로 시작하지만 직함 뒤에 흔한 말. `NOT_NAMES` 에 더하지 않음: 이름 + 직함 판정까지 느슨해짐
# shortcut: 이 밖의 말("과장 기본 연봉")은 이름으로 보아 기준표 문장도 가림(연봉이 남는 쪽보다 더 가리는 쪽), 탐지 모델로 바꿀 때 함께 풂
_PHRASE = re.compile(rf"[^{SURNAMES}].*[의해한는된할은을를에]|.*(?:[하되]며|하고|하면|하되|하여|되고|되면|년도|에서|으로|까지|부터|에게|마다)")  # 직함 앞의 꾸미는 말과 잇는 말: `회사의 사원` · `지원하며 팀장이`
AFTER_TITLE = NOT_NAMES | frozenset("이상 이하 이내 이외 이후 제외 전원 임금 성과급 지급 인상 한도 구간 기간 연간 기준표 승인 전결 지시 주관 신청 안내 기안 명의 서명 위임".split())
_NAME_AFTER_ROLE = re.compile(rf"(?:성명|성함|이름|근로자|직원|사원|피고용인)[\s*_]*+[:：]?[\s*_]*+({_SURNAME}[가-힣]{{1,2}})(?![가-힣])")  # `근로자 홍길동(이하 “을”)`
_BARE_NAME = re.compile(r"(?<![가-힣\d])([가-힣]{3})(?<![은이가인한시상성서용형기을를만다고하나지])(?:은|는|이|가|의|을|를|에게|께)?(?![가-힣])")
# 이름 뒤에 낱말 하나가 더 옴: 목록에 없는 직함(`김민준 매니저`)이나 `본인`. 문장(`salary`)과 표의 칸이 같이 쓰고, 앞의 것이 이름인지는 `is_before_a_word`
NAME_AND_WORD = r"([가-힣]{3,4}?)\s++[가-힣A-Za-z]{1,10}"
_NAME_AND_WORD = re.compile(NAME_AND_WORD)

# --- 표의 칸 ---
_NAME = re.compile(rf"({_SURNAME}[가-힣○]{{1,2}})(?:씨|님)?")
# 성씨 글자로 시작하는 다른 말의 끝 글자와 앞머리: 정규직 · 지급액 · 연구팀 · 지원금, 부서 이름, 때(인상 전 · 조정 후)
_NOT_A_NAME = re.compile(
    r"[직급액률팀금]$|^(?:주니어|(?:인사|노무|정보|지원|기획|전산|전략|안전|구매|홍보)[팀부실]?)$|^(?:연봉|임금|수당)|^(?:인상|조정|변경|정산|전환|신청|지급|기준|공제|소급|이전|이후)(?:전|후|일|분|월)$")
# 성씨 글자로 시작하는 2 ~ 3자의 다른 말. 앞의 묶음은 급여 규정에서 사람 자리에 오는 말, 뒤는 사규 · 양식의 표에 실제로 나온 말
_OTHER_WORDS = frozenset("""
 배우자 조부모 조모 고모 모친 장인 장모 자녀 손자녀 유족 유가족 임신부 임산부 유공자 신규자 고령자 장애인 연장자 지원자 신청인 신청자 신고인 신고자 피해자 이용자 구매자 소비자
 채용자 임용자 우수자 인수자 노동자 제안자 제공자 추천자 여행자 방문자 방문객 공급자 고용인 고용주 광고주 지배인 전문가 강사 강연자 조교수
 연구원 공무원 임직원 구성원 조리원 안내원 지도원 조사원 주방원 임원 임원진 경영진 직원 소장 원장 지점장 지사장 공장장 이사회 이사장 조장 반장 연구소 연구직
 전년도 금년도 전년 금년 전월 당월 전분기 하반기 성수기 정수기 신호기 임신기 육아기 기준일 공고일 변경일 공휴일 주휴일 지급처 추가분 주간조 국내 국외 인원수 기준선 전용선 남성용 여성용
 유류비 인건비 연구비 연료비 노무비 진료비 유지비 구입비 공사비 주거비 주차비 임차비 전기비 수도비 홍보비 도서비 고정비 변동비 여비 정비 장비
 안정성 유해성 우수성 유용성 안전성 전문성 공정성 정확성 신뢰성
 설명 구분 이름 성명 기능 한국 권고 선택 방식 용어 허용 공통 조의 인정 서브넷 유형 성공 전결 조건부 선물 공가 제도 제도명 기타 주민세 조항 기본값 방향 기관 윤리 소계 성적 나이 고졸 공식 고객 구독 주체 은행 마스터 노드
 주문서 모바일 국가 홍콩 정산 주류 장물 송신 임의 최대값 라우트 표기 노란색 연산자 원격 권한 유럽 정상 주의 공지 문서 제목 표시 신규 유지 이상 이하 이전 이후 본인 직접 현금 현장 주간 야간 연간 기간 전원 공휴
 우수상 모범상 공로상 인재상 최우수 고정형 이동형 유지형 변동형 이상형 신유형 정수형 금고형 고정식 이동식 표현식 전화기 소화기 전동기 채용시 임용시 전환시 용인시 원주시 나주시
 민원인 송화인 변호인 진정인 유용인 원고인 원주민 이재민 소유주 도우미 현재원 국정원 연수원 방호원 원예원 고시원 원민원 천만원 백만원 유효성 표준성 최신성 신규성 도덕성 민주성 인화성 유동성
 정해진 최우선 조건상 주재원 기안서 고도화 방한화 문서고
 이미지 소재지 주소지 차고지 연고지 국유지 홍보지 인근지 정보화 표준화 최소화 문서화 이유서 제안서 지원서 신고서 명세서 기준서 진정서 고지서 지정서 인지세 이동성 기동성 조정자 지시자 주정자
""".split()) | NOT_NAMES
# `김지은` 처럼 읽히는 `기준은` · `신고는` 의 앞말. 낱말이 뒤에 더 오는 자리에서만 봄
_BEFORE_PARTICLE = frozenset("""
 안건 권한 위원 표준 연결 변경 지원 신고 표현 기한 기일 오해 조건 전환 이용 정지 조정 한정 안정 지정 추정 선정 제정 공정 원정 방지 금지 인지 표지 인하 지하 추가 인가 허가 원가 정가 시가 국가 하나 이주 전주
 공주 원주 임시 한시 제시 지시 공시 최소 주소 장소 연소 구성 조성 인성 최고 공고 원고 정보 홍보 공보 전세 조세 기재 소재 주재 인재 형태 문서 이유 이자 유예 전보 이수 지수 연수 인수 특수 진수 우수 주기 정기 분기
""".split())
_KNOWN_WORDS = _BEFORE_PARTICLE | AFTER_TITLE | _OTHER_WORDS
# 이름에 흔한 글자. 이름표가 없는 자리에서는 두 글자가 모두 여기 들 때만 이름으로 봄
_GIVEN = "지민재준서다수하정태예성우동현진은규연영채찬혜윤결빈훈시주종승희소나유상경아리루한병보건세원창신용고효광강균슬범순미형두철석인옥길웅덕만율안근숙일선호익학홍환화향춘○"
_CLEAR = re.compile(rf"{_SURNAME}(?:[{_GIVEN}도해기나이][{_GIVEN}가겸교온완욱이탁택란람림린섭식엽중혁흠기]|[영순미정경숙춘옥명말화]자|[지시]후)")


# --- 급여의 주인을 가리키는 말 ---
PERSON_LABEL = re.compile(  # 표의 이름표
    r".*성명|성명(?:[/·,]|및).*|사원명(?:(?:[/·,]|및).*)?|성함|(?:임?직원|근로자|종업원|대상자|수급자|수령인|담당자|강사)명"
    r"|(?:임?직원|사원|근로자|종업원|대상자|수급자|수령인|담당자|강사)이름|사번|사원번호|직원번호")
# `홍길동의 급여` · `홍길동 연봉` · `홍길동(과장)의 2026년 연봉` · `홍길동 매니저의 연봉`. 조사가 없는 꼴은 조사나 흔한 뒷말로 끝나면(`인정한 급여` · `채용시 임금`) 이름으로 보지 않음.
# 앞을 보기만 함: 앞말과 이름이 이어지면(`지원자 홍길동 연봉`) 말마다 견줘야 함
_NAMED_PAY = re.compile(rf"(?<![가-힣])(?=(?:([가-힣]{{3,4}}?)(?:\([^)]{{1,10}}\))?(?:의\s*|(?<![은이가인한시상성서용형기])\s+)|{NAME_AND_WORD}\s+)"
                        rf"(?:(?:19|20)\d\d년도?\s*|[상하]반기\s*|계약\s*|월\s*|기준\s*)*(?:{PAY_WORDS}))")
_SOMEONES = re.compile(r"(?:대상자?|성명|이름|name|employee)\s?[:：=]", re.I)  # 값이 이름의 꼴이 아니어도: `name=Priya` · `성명: 바트바야르`
_LABELLED = re.compile(r"(?:성명|성함|이름|대상자?|수신|근로자|합격자)[\s*_]*+[:：|][\s*_]*+([가-힣]{2,4})(?![가-힣])")  # `성명: 홍길동`
_SIGNED = re.compile(r"(?:(?:지원자|합격자|신청인|근로자|본인)\s?[:：(]?\s?)?[가-힣]{2,4}\s?\)?\s?\((?:인|서명)\)")
# 급여의 주인이 아니라 그 일을 맡은 사람: `담당: 인사팀 홍길동(내선 2231)` · `문의는 홍길동 대리에게`
# 이름표와 그 값만: 하는 일을 적은 글(`홍길동은 결제를 담당한다`)과 이름표 앞의 사람은 아님
_ASKED_LABEL = r"(?:(?:담당|문의|작성|기안|검토|승인|결재|접수|조사)(?:자|처)?|책임자?)\s?[:：|]"
_ASKED = re.compile(rf"(?:{_ASKED_LABEL}|문의(?:자|처)?는\s)[\s*|]*+(?:(?!{_ASKED_LABEL})[^:：|]){{0,40}}")
_CELL_END = re.compile(r"[|\t]|</t[dhr]>")
_BARE_NAME_IN = 100  # 이보다 짧은 문장에서만 직함 없는 이름을 찾음: 긴 글에는 이름처럼 읽히는 말(`마진율`)이 많음


def _without_particle(word: str) -> str:
    return re.sub("[의은는이가을를도와과]$", "", word)


def _added(title: str) -> str:
    """회사가 더한 직함 하나의 꼴. 글자 그대로이고, 더 긴 말의 앞부분(`프로` 와 `프로그램`)은 아님."""
    return r"\s+".join(map(re.escape, title.split())) + rf"(?=님?{_PARTICLE}?(?![가-힣A-Za-z]))"


class People:
    """사람 이름 판정 한 벌: 코드의 직함에 회사가 더한 직함(설정 `input_pii_policy.person_titles`)까지. `people` 로 만듦."""

    def __init__(self, added: tuple[str, ...]) -> None:
        added = tuple(unicodedata.normalize("NFC", title) for title in added)
        titles = "|".join((TITLES, *map(_added, added)))
        self.titles = frozenset((*TITLES.split("|"), *("".join(title.split()).lower() for title in added)))  # 표의 이름표와 견주는 꼴
        self._not_names, self._after_title, self._other_words = (words | self.titles for words in (NOT_NAMES, AFTER_TITLE, _OTHER_WORDS))
        self._stems = _KNOWN_WORDS | self.titles
        self._named_title = re.compile(rf"([가-힣]{{1,4}})\s+(?:{titles})(?!회|{OF_A_GRADE})")  # 이름 + 공백 + 직함. "과장급" · "이사회"는 아님
        self._titled_name = re.compile(rf"(?:{titles})(?=\s+({_SURNAME}[가-힣]{{1,2}}){_PARTICLE}?(?![가-힣]))")
        self._name_title = re.compile(rf"(?:({_SURNAME}[가-힣○]{{1,2}})[\s/·,]+|({_SURNAME}[가-힣○]{{2}}))(?:{titles})")
        self._title_name = re.compile(rf"(?:{titles})[\s/·,]+({_SURNAME}[가-힣○]{{2}})")

    def _name_in(self, label: str, text: str) -> str | None:
        """칸에 이름만, 또는 이름과 직함만 있으면 그 이름. `label` 은 꾸밈과 빈칸을 뗀 글."""
        if m := _NAME.fullmatch(label):
            return m[1]
        if m := self._name_title.fullmatch(text) or self._title_name.fullmatch(text):
            return next(filter(None, m.groups()))
        return None

    def is_name(self, label: str, text: str) -> bool:
        """`이름` 칸의 값이 사람 이름인지. 이름 자리에 온 것이라 알려진 다른 말이 아니면 이름으로 봄."""
        name = self._name_in(label, text)
        if name is None or name in self._other_words:
            return False
        return _NOT_A_NAME.search(name) is None

    def is_clear_name(self, label: str, text: str) -> bool:
        """이름표가 없거나 `대상자` 처럼 사람이 아닌 말도 오는 자리에서도 이름으로 볼 만한지. 이름 두 글자가 모두 이름에 흔한 글자.
        그런 이름이면 뒤에 모르는 낱말이 하나 더 있어도 됨(`김민준 매니저`)."""
        if (m := _NAME_AND_WORD.fullmatch(text)) and self.is_before_a_word(m[1]):
            return True
        return self.is_name(label, text) and _CLEAR.fullmatch(self._name_in(label, text) or "") is not None

    def is_before_a_word(self, name: str) -> bool:
        """뒤에 모르는 낱말이 하나 오는 말이 틀림없는 이름인지. `우수한 직원` · `기준이 되는` · `기준은 매월` 처럼 꾸미는 말이나 말 + 조사로 읽히면 아님."""
        if name[-1] in "한이가만고":
            return False
        return not self._is_a_word(name) and self.is_clear_name(name, name)

    def is_labelled_with_a_name(self, text: str) -> bool:
        """`성명: 홍길동`."""
        return any(self.is_name(m[1], m[1]) for m in _LABELLED.finditer(text))

    def introduces_a_person(self, line: str) -> bool:
        """표 앞의 글이 그 표의 사람을 밝히는지: `성명: 홍길동` · `근로자 홍길동(이하 “을”)`."""
        return any(self.is_clear_name(m[1], m[1]) and _without_particle(m[1]) not in self._after_title for m in _NAME_AFTER_ROLE.finditer(line))

    def has_a_bare_name(self, sentence: str) -> bool:
        """직함 없이 이름만: `홍길동은 월 300만 원에`. 흔한 뒷말로 끝나는 것(`인정한` · `기준은`)은 이름으로 보지 않음."""
        return any(self.is_clear_name(m[1], m[1]) for m in _BARE_NAME.finditer(sentence))

    def is_someone(self, unit: str) -> bool:
        """사람을 가리키는 말이 있는지: 씨 · 님 · 사번, 이름 + 직함, 이름 + 급여, 이름표(`성명`), 이름만 든 칸, 짧은 문장의 이름. 직함만 있으면 아님."""
        if any(pattern.search(unit) for pattern in (HONORIFIC, NAMED_HONORIFIC, _SOMEONES)) or any(tells(unit) for tells in (self._is_titled, self.introduces_a_person, self._has_named_pay)):
            return True
        cells = {cell for raw in set(_CELL_END.split(unit)) if (cell := raw.strip(" *"))}
        if any(PERSON_LABEL.fullmatch(cell) or self.is_clear_name(cell, cell) for cell in cells):
            return True
        return "|" not in unit and any(self.has_a_bare_name(sentence) for _, sentence in sentences(unit) if len(sentence) <= _BARE_NAME_IN)

    def _is_titled(self, unit: str) -> bool:
        """이름 + 직함. 표의 줄에는 `정규직 사원` 같은 종류가 많아 성만 적은 것(`강 대리`)이나 틀림없는 이름만."""
        if "|" not in unit:
            return self.names_someone_like_a_name(unit)
        names = [m[1] for pattern in (self._named_title, self._titled_name) for m in pattern.finditer(unit)]
        clear = [name for name in names if self.is_clear_name(name, name)]
        return any(name in SURNAMES for name in names) or any(_without_particle(name) not in self._after_title for name in clear)

    def introduces_someone(self, unit: str) -> bool:
        """누구에 관한 글인지 밝히는 줄: `성명: 홍길동` · `홍길동 님` · 이름(과 직함)만 든 줄."""
        alone = unit.strip(" #*>-")
        if self.is_clear_name(alone.replace(" ", ""), alone) or self.introduces_a_person(unit):
            return True
        return any(self.is_name(m[1], m[1]) for pattern in (_LABELLED, NAMED_HONORIFIC) for m in pattern.finditer(unit))

    def has_signed(self, text: str) -> bool:
        """서명 자리: `본인 홍길동 (인)`."""
        return _SIGNED.search(text) is not None

    def without_asked(self, unit: str) -> str:
        """담당 · 문의 · 작성 이름표와 그 값을 빈칸으로. 글의 길이는 그대로."""
        return _ASKED.sub(lambda m: " " * len(m[0]), unit)

    def _has_named_pay(self, unit: str) -> bool:
        return any(self.is_before_a_word(m[2]) if m[2] else self.is_clear_name(m[1], m[1]) for m in _NAMED_PAY.finditer(unit))

    def _has_titled_name(self, unit: str) -> bool:
        """직함 + 이름. `이상은` 처럼 말 + 조사로도 읽히면 이름으로 보지 않음."""
        return any(self._after_title.isdisjoint((m[1], _without_particle(m[1]))) for m in self._titled_name.finditer(unit))

    def names_someone_like_a_name(self, unit: str) -> bool:
        """직함 앞의 말이 이름의 꼴이나 성 한 글자."""
        return self._has_titled_word(unit, lambda name: self.is_name(name, name) and not self._is_a_word(name) if len(name) > 1 else name in SURNAMES)

    def names_a_person(self, unit: str) -> bool:
        """`성명: 이름`, 이름 + 직함이나 직함 + 이름. 직함 앞의 말이 이름의 꼴이 아니어도: 견줄 명부가 없는 곳에서 봄."""
        return self._has_titled_word(unit, lambda name: True)

    def may_name_a_person(self, unit: str) -> bool:
        """직함 앞의 말이 이름의 꼴은 아니지만 드문 성씨의 이름일 수도 있음: `경태현 전무`."""
        return self._has_titled_word(unit, lambda name: not self._is_a_word(name))

    def _has_titled_word(self, unit: str, is_name: Callable[[str], bool]) -> bool:
        if self.is_labelled_with_a_name(unit) or self._has_titled_name(unit):
            return True
        words = (m[1] for m in self._named_title.finditer(unit) if m[1] not in self._not_names)
        return any(is_name(word) for word in words if _PHRASE.fullmatch(word) is None)

    def _is_a_word(self, name: str) -> bool:
        """`한도는` · `기준은`: 다른 말 + 조사."""
        stem = _without_particle(name)
        return stem != name and stem in self._stems


# --- 직원 명부 ---
_WORD = re.compile(r"[가-힣]+|[^\W\d_가-힣]+")
_NUMBER_WORD = re.compile(rf"{_WORD.pattern}|\d+")
_GAP = re.compile(r"\s+")
_BEFORE_NUMBER = re.compile(r"(?<![A-Za-z0-9_,.-])")
_AFTER_NUMBER = re.compile(r"(?![A-Za-z0-9_-]|[,.]\d|[원십백천만억명건개])")  # 뒤에 한글이 와도 되고 붙여 쓴 단위만 아님: `H190111의`
_AFTER_NAME = re.compile(rf"(?:{PARTICLES}){{0,2}}(?![가-힣A-Za-z])")  # 조사는 둘까지 겹침(`으로부터`)
_WHEN = r"(?:(?:20\d\d년도?|내년도?|올해|금년도?|작년|[상하]반기|계약|월)\s?)*"
_TITLE_AFTER = re.compile(rf"\s?(?:님|씨|귀하|{TITLES}|매니저|연구원)(?!{OF_A_GRADE})|에게|께|의?\s?{_WHEN}(?:{PAY_WORDS})")
_PAY_AFTER = re.compile(rf"의?\s?{_WHEN}(?:{PAY.pattern})", re.I)
_CELL_AFTER = re.compile(r"\s{0,3}(?:[|\t(,:/<\n]|$)")
_CELL_BEFORE = re.compile(r"(?:^|[|\t\n:：,/>])[ *]{0,3}$")


class Needs(IntEnum):
    """그 자리를 사람으로 보려면 있어야 하는 것: 다른 번호나 다른 말과 같을 수 있어서."""
    NOTHING = 0
    PAY_NEAR = 1  # 급여를 말하는 글이 가까움
    PAY_BESIDE = 2  # 급여를 말하는 글과 금액이 같은 문장에


class Listed(NamedTuple):
    start: int
    end: int
    is_number: bool
    needs: Needs
    is_paid: bool  # 같은 줄의 바로 뒤가 급여 낱말: 담당 이름표의 값이어도 급여의 주인


class _Values:
    """명부의 값들. 글과 같은 방법으로 토막 내, 토막과 그 사이를 적힌 그대로 견줌. 값이 늘어도 토막마다 집합에서 찾는 값만 듦."""

    def __init__(self, word: re.Pattern) -> None:
        self._word = word
        self._keys: set[tuple[str, ...]] = set()
        self._counts: defaultdict[str, set[int]] = defaultdict(set)  # 첫 토막 → 그 값들의 토막 수
        self._hangul_starts: set[str] = set()
        self._longest = 0  # 가장 긴 첫 토막

    def add(self, value: str) -> None:
        words = [*self._word.finditer(value)]
        key = _key(value, words)
        self._keys.add(key)
        self._counts[key[0]].add(len(words))
        if len(words) == 1 and "가" <= key[0][0] <= "힣":
            self._hangul_starts.add(key[0][0])
        self._longest = max(self._longest, len(key[0]))

    def _token_counts(self, token: str) -> set[int]:
        counts = set(self._counts.get(token, ()))
        if "가" <= token[0] <= "힣" and token[0] in self._hangul_starts:
            counts.add(1)
        return counts

    def _ends_at(self, text: str, words: list[re.Match], i: int) -> list[int]:
        counts = self._token_counts(words[i][0].casefold())
        if not counts:
            return []
        return [end for count in sorted(counts, reverse=True) if i + count <= len(words) for end in self._ends(text, words[i:i + count])]

    def found(self, text: str) -> Iterator[list[tuple[int, int]]]:
        """자리마다 거기서 시작하는 값들의 (시작, 끝). 긴 것부터."""
        words = [*self._word.finditer(text)] if self._keys else []
        for i, m in enumerate(words):
            if ends := self._ends_at(text, words, i):
                yield [(m.start(), end) for end in ends]

    def _ends(self, text: str, words: list[re.Match]) -> Iterator[int]:
        """마지막 토막에서 값이 끝나는 자리. 한글은 뒤에 다른 말이 붙으므로 앞부분만 같아도."""
        *before, last = _key(text, words)
        if not "가" <= last[0] <= "힣":
            return iter([words[-1].end()] if (*before, last) in self._keys else [])
        lengths = range(len(last) if before else min(len(last), self._longest), 0, -1)
        return (words[-1].start() + length for length in lengths if (*before, last[:length]) in self._keys)


def _key(text: str, words: list[re.Match]) -> tuple[str, ...]:
    """토막과 그 사이의 글을 번갈아. 빈칸은 몇 칸이든 하나."""
    key = [words[0][0].casefold()]
    for a, b in zip(words, words[1:]):
        key += [_GAP.sub(" ", text[a.end():b.start()]), b[0].casefold()]
    return tuple(key)


class Staff:
    """직원 명부의 이름과 사번. 문서 하나에 나온 것을 한 번에 찾음. 이름과 사번은 밖으로 내지 않음."""

    def __init__(self, rows: Iterable[tuple[str | None, str | None]]) -> None:
        self._names, self._numbers = _Values(_WORD), _Values(_NUMBER_WORD)
        for name, number in rows:
            name, number = (unicodedata.normalize("NFC", value or "") for value in (name, number))
            if _letters(name) > 1:
                self._names.add(name)
            if len(number.strip()) > 3 and _NUMBER_WORD.search(number):  # 더 짧은 것은 어느 수와도 같음
                self._numbers.add(number)

    def places(self, text: str) -> Iterator[Listed]:
        for spans in self._numbers.found(text):
            yield from (_listed(text, span, True, Needs.PAY_NEAR) for span in spans if _BEFORE_NUMBER.match(text, span[0]) and _AFTER_NUMBER.match(text, span[1]))
        for spans in self._names.found(text):
            known = ((span, _needs(text, *span)) for span in spans)
            yield from (_listed(text, span, False, needs) for span, needs in known if needs is not None)


def _letters(name: str) -> int:
    return sum(map(len, _WORD.findall(name)))


def _listed(text: str, span: tuple[int, int], is_number: bool, needs: Needs) -> Listed:
    after = text[span[1]:span[1] + 40].split("\n")[0]
    return Listed(*span, is_number, needs, _PAY_AFTER.match(after) is not None)


def _needs(text: str, start: int, end: int) -> Needs | None:
    """세 글자부터는 뒤에 무엇이 오든 사람일 수 있음. 두 글자는 다른 말의 앞부분과 같을 수 있어 낱말의 끝이나 조사가 와야 하고,
    아는 말(`이상` · `유지`)과 같으면 직함이나 급여 낱말이 바로 뒤에 오거나 칸이 이름만일 때만(2026-12-29 사용자: 비는 자리는 탐지 모델의 몫)."""
    after = text[end:end + 20]
    if _CELL_AFTER.match(after):
        is_told = _CELL_BEFORE.search(text[max(0, start - 5):start]) is not None
    else:
        is_told = _TITLE_AFTER.match(after) is not None
    if is_told:
        return Needs.NOTHING
    is_whole = _AFTER_NAME.match(after) is not None
    if _letters(text[start:end]) > 2:
        return Needs.NOTHING if is_whole else Needs.PAY_NEAR
    return Needs.PAY_BESIDE if is_whole and text[start:end] not in _KNOWN_WORDS else None


@lru_cache(maxsize=8)
def people(titles: tuple[str, ...] = ()) -> People:
    """`titles` 는 회사가 더한 직함. 같은 목록이면 정규식을 다시 만들지 않음."""
    return People(titles)
