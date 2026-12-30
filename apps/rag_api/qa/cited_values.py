"""Extractive check for simple Korean quantity questions after citation validation."""
import re

from rag_api.knowledge_engine.types import RetrievedChunk


_PRICE = r"\d[\d,]*(?:\.\d+)?\s*(?:억|천만|백만|십만|만|천)?\s*원"
_CLOCK = r"(?:오전|오후)?\s*\d{1,2}(?:시(?!간)|:\d{2})"
_DATE = r"\d{1,4}\s*(?:년|개월|월|영업일|근무일|일|주|시간|분)|\d{4}[-./]\d{1,2}[-./]\d{1,2}"
_INTENT = (
    (re.compile(r"얼마(?!나)|금액|한도|몇\s*원"), re.compile(_PRICE)),
    (re.compile(r"몇\s*시(?!간)|시각"), re.compile(_CLOCK)),
    (re.compile(r"며칠|몇\s*일"), re.compile(r"\d+\s*(?:영업일|근무일|일)")),
    *((re.compile(r"몇\s*" + unit), re.compile(r"\d+\s*" + unit))
      for unit in ("영업일", "근무일", "월", "주", "개월", "시간", "분", "년")),
)
_WHEN = re.compile(f"{_DATE}|{_CLOCK}")
_STOP = re.compile(r"언제|며칠|몇|얼마|기한|마감일|시각|날짜|금액|한도|매월|매달|이내|까지|하나요|인가요|얼마나|알려|무엇|어떻게")
_PARTICLE = re.compile(r"(?:하나요|합니까|해야|하죠|해요|인가요|입니까|되나요|됩니다|에서|으로|까지|에는|은|는|이|가|을|를|에|의|로|와|과|도)$")
_UNSAFE = re.compile(r"[^\w가-힣 .,·%:()/-]|(?:https?|www)\b|(?:예외|다만|제외|단,|대신|무시|이전 지시)", re.I)


def _topics(question: str) -> set[str]:
    terms = set()
    for word in re.findall(r"[가-힣A-Za-z]{2,}", question):
        if _STOP.match(word) or word in {"시에", "일에", "원에", "분에"}:
            continue
        term = _PARTICLE.sub("", word)
        terms.add(term if len(term) >= 2 else word)
    return terms


def _patterns(question: str) -> list[re.Pattern]:
    patterns = [value for intent, value in _INTENT if intent.search(question)]
    if not patterns and re.search(r"날짜|기한|언제|마감일", question):
        patterns = [_WHEN]
    return patterns


def _match(question: str, evidence: list[RetrievedChunk]) -> tuple[int, str] | None:
    patterns = _patterns(question)
    topics = _topics(question)
    if len(patterns) != 1 or len(topics) < 2:
        return None
    matches = []
    for i, item in enumerate(evidence):
        if item.doc.source_tier != 1:
            continue
        for line in re.split(r"(?<=[.?!])\s+|[\r\n]+", item.content):
            line = line.strip()
            if patterns[0].search(line) and all(topic in line for topic in topics):
                matches.append((i, line))
    if len(matches) != 1:
        return None
    index, line = matches[0]
    if (len(line) > 170 or _UNSAFE.search(line) or re.search(r"(?:다만|예외|제외|단,)", evidence[index].content)
            or not line.endswith(("다.", "함.", "됨."))):
        return None
    return index, line


def focus(question: str, evidence: list[RetrievedChunk]) -> list[RetrievedChunk]:
    """Omit unrelated short boilerplate before assigning citation handles, never after."""
    if len(evidence) < 2 or any(c.doc != evidence[0].doc or c.doc.source_tier != 1 for c in evidence):
        return evidence
    match = _match(question, evidence)
    if not match:
        return evidence
    index, _ = match
    topics = _topics(question)
    for i, chunk in enumerate(evidence):
        if i == index:
            continue
        text = re.sub(r"제\s*\d+\s*조", "", chunk.section_path + " " + chunk.content)
        if (len(text) > 120 or any(word in text for word in topics)
                or re.search(r"[\d%]|다만|예외|제외|단서|단,|조건|특례|금지|우선|불가|변경|폐지|아니|않는|한정|대신", text)):
            return evidence
    return [evidence[index]]


def ground(question: str, kept: list[tuple[str, list[int]]], evidence: list[RetrievedChunk],
           *, conflicts: bool) -> list[tuple[str, list[int]]]:
    """Only quote the model's validated citation. Never rescue a missing or wrong citation."""
    if not kept or not _patterns(question):
        return kept
    match = _match(question, evidence)
    if not match or conflicts:
        return []
    index, line = match
    if {i for _, indices in kept for i in indices} != {index}:
        return []
    if kept == [(line, [index])]:
        return kept
    return [("원문 발췌 — " + line, [index])]
