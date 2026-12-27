"""글에서 사람을 이름으로 가리키는 자리를 찾음(이름 + 직함, 직함 + 이름). 급여 가리기와 용어 후보가 같이 씀."""
import re

TITLES = "사원|주임|대리|과장|차장|부장|팀장|실장|본부장|이사|상무|전무|사장|대표|선임|책임|수석"
_NAMED_TITLE = re.compile(rf"([가-힣]{{1,4}})\s+(?:{TITLES})(?![가-힣]*급)")  # 이름 + 공백 + 직함. "과장급"은 아님
# ponytail: 직함 앞이 이름인지는 말 목록으로만 거름. 기준표가 이 목록 밖의 말을 쓰면 잘못 가림 → 사례가 나오면 목록에 더함
NOT_NAMES = frozenset([
    *"모든 각 해당 전체 일반 신입 정규 소속 담당 기존 경력 직급 동일 상위 하위".split(),
    *TITLES.split("|"), *"급여 연봉 월급 기본급 상여 상한 하한 기준 평균 최저 최고 초임 직책별 직급별 직위별".split()])  # 급여 기준표의 말(15차 1절 1번)
# 직함 + 공백 + 이름(2026-12-27 사용자: 특정 사람의 연봉은 어느 문서에도 남으면 안 됨). 이름은 성씨로 시작하는 2 ~ 3자, 뒤에 조사는 됨
SURNAMES = ("김이박최정강조윤장임한오서신권황안송류전홍고문양손배백허유남심노하곽성차주우구민진지엄채원천방공현함변염여추도소석선설마길"
             "연위표명기반왕금옥육인맹제모나라탁국어은편용")
LONG_SURNAMES = "남궁|황보|제갈|선우|독고|사공|서문"
_TITLED_NAME = re.compile(rf"(?:{TITLES})(?=\s+((?:{LONG_SURNAMES}|[{SURNAMES}])[가-힣]{{1,2}})(?:[의은는이가을를께도와과]|에게|께서)?(?![가-힣]))")
# 성씨 글자로 시작하지만 직함 뒤에 흔한 말. `NOT_NAMES` 에 더하지 않음: 이름 + 직함 판정까지 느슨해짐
# shortcut: 이 밖의 말("과장 기본 연봉")은 이름으로 보아 기준표 문장도 가림(연봉이 남는 쪽보다 더 가리는 쪽), 탐지 모델로 바꿀 때 함께 풂
AFTER_TITLE = NOT_NAMES | frozenset("이상 이하 이내 이외 이후 제외 전원 임금 성과급 지급 인상 한도 구간 기간 연간 기준표".split())


def _has_titled_name(unit: str) -> bool:
    """직함 + 이름. `이상은` 처럼 말 + 조사로도 읽히면 이름으로 보지 않음."""
    return any(AFTER_TITLE.isdisjoint((m[1], re.sub("[의은는이가을를도와과]$", "", m[1]))) for m in _TITLED_NAME.finditer(unit))


def names_a_person(unit: str) -> bool:
    """이름 + 직함이나 직함 + 이름."""
    if _has_titled_name(unit):
        return True
    return any(m[1] not in NOT_NAMES for m in _NAMED_TITLE.finditer(unit))
