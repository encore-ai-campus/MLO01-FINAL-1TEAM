"""질문 읽기(Query Analyzer, qa 계획 3.2): 절차 · 개인 조회 · 처리 현황인지, 어느 부서를 말하는지, 근거가 없을 때 어느 메뉴로 안내할지.
낱말 목록과 문장 맺음은 rules.yaml. 낱말은 글자의 앞뒤가 아니라 형태소로 가림: `물품의` 의 `품의`, `DCS` 의 `CS` 는 낱말이 아님."""
import re
from collections.abc import Iterator
from dataclasses import dataclass
from functools import cached_property

from rag_api.rules.values import Rules, Words, WordsThen
from rag_shared.tokenize import _normalize, morphemes

NOUN = ("N", "XPN", "SL", "SN", "SH")  # 명사로 이어진 말을 이루는 품사의 앞 글자


@dataclass(frozen=True)
class Analysis:
    text: str               # 이어진 공백을 하나로 줄인 질문
    procedure: bool         # 절차 질문 → graph_hybrid
    personal_lookup: bool   # 개인·실시간 조회 → 근거 부족 응답의 그룹웨어 안내에만 씀
    case_status: bool       # 특정 건의 처리 현황 조회 → 찾지 않고 근거 부족 + 그룹웨어 안내
    guide: str | None       # 그룹웨어 안내의 이름(`answer_texts.personal_guides`). 맞는 메뉴가 없으면 None
    depts: tuple[str, ...]  # 질의가 지목한 부서(R2 기준 부서, 2단계)


class Reading:
    """질문 하나. 목록의 낱말과 글자가 같은 자리가 있을 때만 한 번 형태소로 나눔."""
    def __init__(self, question: str):
        self.text = _normalize(question)

    @cached_property
    def _edges(self) -> tuple[set[int], set[int], list[int], set[int]]:
        """(형태소가 시작하는 자리, 끝나는 자리, 명사가 아닌 형태소가 시작하는 자리, 수가 끝나는 자리)."""
        found = morphemes(self.text)
        others, numbers = [t.start for t in found if not t.tag.startswith(NOUN)], {t.end for t in found if t.tag == "SN"}
        return {t.start for t in found}, {t.end for t in found}, others, numbers

    def _whole(self, start: int, end: int) -> bool:
        """낱말 하나로 쓰였는지: 형태소의 경계에서 시작하고 끝나며, 앞말에 붙어 있으면 명사로만 이루어짐(구매품의 = 구매품 + 의).
        수에 바로 붙은 말은 세는 말(2연차). `1:1` 은 수가 아니라 1:1문의 의 문의 는 낱말."""
        starts, ends, others, numbers = self._edges
        before = self.text[start - 1:start]
        if start in numbers or not (start in starts and end in ends):
            return False
        return not before.isalnum() or not any(start <= at < end for at in others)

    def find(self, words: Words) -> Iterator[int]:
        """목록의 낱말이 끝나는 자리마다."""
        return (m.end() for word in words for m in word.finditer(self.text) if self._whole(*m.span()))

    def has(self, words: Words) -> bool:
        return next(self.find(words), None) is not None

    def asks(self, rule: WordsThen) -> bool:
        """목록의 낱말 뒤가 정한 맺음으로 끝나는지."""
        return any(rule.then.fullmatch(self.text, end) for end in self.find(rule.words))


def analyze(question: str, rules: Rules, name_parts: dict[str, tuple[str, ...]]) -> Analysis:
    """부서는 이름 조각 뒤에 부서·팀·세칙이 올 때(예: 영업부서 세칙).
    개념·조항 번호 판별은 하지 않음 — ponytail: 쓰는 곳이 생기면(개념은 retrieve 가 맞춤).
    이어진 공백을 줄인 글에 견줌: 긴 공백에서 정규식의 되짚기가 끝나지 않으면 앱 전체가 멈춤."""
    question = " ".join(question.split())
    read = Reading(question)
    hit = lambda patterns: any(p.search(question) for p in patterns)
    status, maybe = hit(rules.case_status_patterns) or read.asks(rules.case_status.sure), read.asks(rules.case_status.unsure)
    personal = any((hit(rules.personal_lookup_patterns), maybe, *map(read.asks, rules.personal_values)))
    guide = next((g.guide for g in rules.groupware_guides if read.has(g.words + g.status_words if status or maybe else g.words)), None)
    depts = tuple(code for code, parts in name_parts.items()
                  if any(re.search(re.escape(p) + r"\s*(부서|팀|세칙)", question) for p in parts))
    return Analysis(question, hit(rules.procedure_patterns), personal, status, guide, depts)
