"""특정 사람의 급여 금액을 글에서 찾음(15차 회신 1절 1번, 2026-12-27 사용자: 특정 사람의 연봉은 어느 문서에도 남으면 안 됨).

가리는 일은 `cleanse.mask_pii`. 무엇이 급여인지는 지키는 규칙이라 설정이 아님.
"""
import re
from collections.abc import Iterable

from rag_shared.person_names import is_clear_name, names_a_person
from rag_shared.salary_left import pay_left
from rag_shared.salary_table import PAY_WORDS, salary_table_spans

SALARY_NOTICES = ("SALARY_HIDDEN", "SALARY_TABLE_LEFT")
_SALARY_WORDS = re.compile(PAY_WORDS)
# `홍길동의 급여` · `홍길동 연봉` · `홍길동(과장)의 2026년 연봉`. 조사가 없는 꼴은 조사나 흔한 뒷말로 끝나면(`인정한 급여` · `채용시 임금`) 이름으로 보지 않음
_NAMED_PAY = re.compile(rf"(?<![가-힣])([가-힣]{{3,4}}?)(?:\([^)]{{1,10}}\))?(?:의\s*|(?<![은이가인한시상성서용형기])\s+)"
                        rf"(?:(?:19|20)\d\d년도?\s*|[상하]반기\s*|계약\s*|월\s*|기준\s*)*(?:{PAY_WORDS})")
_HONORIFIC = re.compile(r"[가-힣A-Za-z]\s?(?:씨|님)(?:(?![가-힣])|(?=[의은는이가을를께도와과]))|사번")  # 뒤에 조사는 됨, "씨앗"은 아님
# 숫자는 금액이 아니어도 이어진 것을 한 번에 지나감(되짚거나 가운데에서 다시 찾지 않음). `원` 까지 맞은 것만 금액
_AMOUNT = re.compile(r"\d[\d,]*+(?:\.\d++)?(?:\s*+(?:[십백천만억]++\s*+\d[\d,]*+(?:\.\d++)?\s*+)*+[십백천만억]*+\s*+(원))?")  # `1억 2,000만 원` 도 하나
_SENTENCE_END = re.compile(r"(?<=[.!?])(\s+)")


def _has_person(unit: str) -> bool:
    """사람을 가리키는 말: 씨·님·사번, `성명: 이름`, 이름 + 직함, 직함 + 이름, 이름 + 급여. 직함만 있는 급여 기준표(직급별 금액)는 사람이 아님."""
    if _HONORIFIC.search(unit) is not None or names_a_person(unit):
        return True
    return any(is_clear_name(m[1], m[1]) for m in _NAMED_PAY.finditer(unit))


def salary_notices(title: str, masked: str, hidden: int) -> tuple[str, ...]:
    """사람이 볼 것. 하나라도 있으면 바로 게시하지 않음(`worker`): 급여로 보고 가린 자리의 수와, 가린 뒤에도 급여로 보이는 금액이 남은 절의 수.
    값은 담지 않음."""
    counts = zip(SALARY_NOTICES, (hidden, pay_left(title, masked)))
    return tuple(f"WARN:{name}:{count}" for name, count in counts if count)


def tells_of_pay(warnings: Iterable[str]) -> bool:
    """판의 경고에 급여의 것이 있는지."""
    return any(warning.split(":")[1] in SALARY_NOTICES for warning in warnings)


def salary_spans(text: str) -> list[tuple[int, int]]:
    """특정 사람의 급여 금액의 위치. 두 규칙(문장 · 표)이 함께 잡은 자리는 하나로 합쳐 앞에서부터."""
    merged: list[tuple[int, int]] = []
    for start, end in sorted((*_sentence_spans(text), *salary_table_spans(text))):
        if merged and start < merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged


def _sentence_spans(text: str) -> Iterable[tuple[int, int]]:
    """한 문장(표는 한 행)에 급여 단어·사람을 가리키는 말이 함께 있으면 금액의 위치를 찾음."""
    offset = 0
    for line in text.split("\n"):
        units = [line] if line.lstrip().startswith("|") else _SENTENCE_END.split(line)
        yield from _unit_salary_spans(units, offset)
        offset += sum(map(len, units)) + 1


def _unit_salary_spans(units: list[str], offset: int) -> Iterable[tuple[int, int]]:
    """한 줄을 나눈 조각(짝수 자리가 문장, 홀수 자리가 문장 사이 공백) 중 급여 문장의 금액 위치."""
    for i, unit in enumerate(units):
        if i % 2 == 0 and _is_salary_sentence(unit):
            yield from ((offset + m.start(), offset + m.end()) for m in _AMOUNT.finditer(unit) if m[1])
        offset += len(unit)


def _is_salary_sentence(unit: str) -> bool:
    return _SALARY_WORDS.search(unit) is not None and _has_person(unit)
