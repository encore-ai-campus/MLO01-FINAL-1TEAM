"""특정 사람의 급여 금액을 글에서 찾음(15차 회신 1절 1번, 2026-12-27 사용자: 특정 사람의 연봉은 어느 문서에도 남으면 안 됨).

가리는 일은 `cleanse.mask_pii`. 무엇이 급여인지는 지키는 규칙이라 설정이 아님.
"""
import re
from collections.abc import Iterable

from rag_shared.person_names import NAME_AND_WORD, People, people
from rag_shared.salary_left import pay_left
from rag_shared.salary_table import salary_table_spans
from rag_shared.salary_words import HONORIFIC, PAY, PAY_WORDS, WON, sentences

SALARY_NOTICES = ("SALARY_HIDDEN", "SALARY_LEFT")
# `홍길동의 급여` · `홍길동 연봉` · `홍길동(과장)의 2026년 연봉` · `홍길동 매니저의 연봉`. 조사가 없는 꼴은 조사나 흔한 뒷말로 끝나면(`인정한 급여` · `채용시 임금`) 이름으로 보지 않음.
# 앞을 보기만 함: 앞말과 이름이 이어지면(`지원자 홍길동 연봉`) 말마다 견줘야 함
_NAMED_PAY = re.compile(rf"(?<![가-힣])(?=(?:([가-힣]{{3,4}}?)(?:\([^)]{{1,10}}\))?(?:의\s*|(?<![은이가인한시상성서용형기])\s+)|{NAME_AND_WORD}\s+)"
                        rf"(?:(?:19|20)\d\d년도?\s*|[상하]반기\s*|계약\s*|월\s*|기준\s*)*(?:{PAY_WORDS}))")


def _has_person(unit: str, who: People) -> bool:
    """사람을 가리키는 말: 씨·님·사번, `성명: 이름`, 이름 + 직함, 직함 + 이름, 이름 + 급여, 이름 + 낱말 하나 + 급여. 직함만 있는 급여 기준표(직급별 금액)는 사람이 아님."""
    if HONORIFIC.search(unit) is not None or who.names_a_person(unit):
        return True
    return any(who.is_before_a_word(m[2]) if m[2] else who.is_clear_name(m[1], m[1]) for m in _NAMED_PAY.finditer(unit))


def salary_notices(title: str, masked: str, hidden: int, titles: tuple[str, ...] = ()) -> tuple[str, ...]:
    """사람이 볼 것. 하나라도 있으면 바로 게시하지 않음(`worker`): 급여로 보고 가린 자리의 수와, 가린 뒤에도 급여로 보이는 금액이 남은 절의 수.
    값은 담지 않음. `titles` 는 회사가 더한 직함: 가릴 때와 같은 것."""
    counts = zip(SALARY_NOTICES, (hidden, pay_left(title, masked, titles)))
    return tuple(f"WARN:{name}:{count}" for name, count in counts if count)


def tells_of_pay(warnings: Iterable[str]) -> bool:
    """판의 경고에 급여의 것이 있는지."""
    return any(warning.split(":")[1] in SALARY_NOTICES for warning in warnings)


def salary_spans(text: str, titles: tuple[str, ...] = ()) -> list[tuple[int, int]]:
    """특정 사람의 급여 금액의 위치. 두 규칙(문장 · 표)이 함께 잡은 자리는 하나로 합쳐 앞에서부터."""
    who = people(titles)
    merged: list[tuple[int, int]] = []
    for start, end in sorted((*_sentence_spans(text, who), *salary_table_spans(text, who))):
        if merged and start < merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged


def _sentence_spans(text: str, who: People) -> Iterable[tuple[int, int]]:
    """한 문장(표는 한 행)에 급여 단어·사람을 가리키는 말이 함께 있으면 금액의 위치를 찾음."""
    offset = 0
    for line in text.split("\n"):
        units = [(0, line)] if line.lstrip().startswith("|") else sentences(line)
        for start, unit in units:
            yield from _unit_salary_spans(unit, offset + start, who)
        offset += len(line) + 1


def _unit_salary_spans(unit: str, offset: int, who: People) -> Iterable[tuple[int, int]]:
    if not _is_salary_sentence(unit, who):
        return ()
    return ((offset + m.start(), offset + m.end()) for m in WON.finditer(unit) if m[1])


def _is_salary_sentence(unit: str, who: People) -> bool:
    return PAY.search(unit) is not None and _has_person(unit, who)
