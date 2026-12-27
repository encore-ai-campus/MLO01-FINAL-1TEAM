"""특정 사람의 급여 금액을 글에서 찾음(15차 회신 1절 1번, 2026-12-27 사용자: 특정 사람의 연봉은 어느 문서에도 남으면 안 됨).

가리는 일은 `cleanse.mask_pii`. 무엇이 급여인지는 지키는 규칙이라 설정이 아님.
"""
import re
from collections.abc import Iterable

from rag_shared.person_names import names_a_person
from rag_shared.salary_table import salary_table_spans

_SALARY_WORDS = re.compile("급여|연봉|월급|기본급|상여")
_HONORIFIC = re.compile(r"[가-힣A-Za-z]\s?(?:씨|님)(?:(?![가-힣])|(?=[의은는이가을를께도와과]))|사번")  # 뒤에 조사는 됨, "씨앗"은 아님
# 숫자는 금액이 아니어도 이어진 것을 한 번에 지나감(되짚거나 가운데에서 다시 찾지 않음). `원` 까지 맞은 것만 금액
_AMOUNT = re.compile(r"\d[\d,]*+(?:(?:\.\d++)?\s*+(?:(?:억|천만|백만|만|천)\s*+)?(원))?")
_SENTENCE_END = re.compile(r"(?<=[.!?])(\s+)")


def _has_person(unit: str) -> bool:
    """사람을 가리키는 말: 씨·님·사번, 이름 + 직함, 직함 + 이름. 직함만 있는 급여 기준표(직급별 금액)는 사람이 아님."""
    return _HONORIFIC.search(unit) is not None or names_a_person(unit)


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
