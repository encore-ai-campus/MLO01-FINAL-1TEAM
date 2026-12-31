"""Post-validation checks for explicit Korean quantity questions, never a retrieval filter."""
import re
import unicodedata
from decimal import Decimal

from rag_api.knowledge_engine.types import RetrievedChunk


_AMOUNT = r"(?:억|천만|백만|십만|만|천)?\s*원"
_TIME = r"시(?!간)|:\d{2}"
_DAY = r"영업일|근무일|일"
_DATE = rf"{_DAY}|년|개월|월|주|시간|분|{_TIME}|[-./]\d{{1,2}}[-./]\d{{1,2}}"
_UNITS = r"영업일|근무일|시간|개월|시|분|일|월|주|년|원"
_ASK = re.compile(rf"(?<![가-힣])(?:얼마(?!나)|며칠|언제|몇\s*(?P<unit>{_UNITS}))")
_SCALE = {"억": 100_000_000, "천만": 10_000_000, "백만": 1_000_000, "십만": 100_000,
          "만": 10_000, "천": 1000, "백": 100, "십": 10, "": 1}
_NUM = r"\d{1,18}(?:,\d{3}){0,5}(?:\.\d{1,6})?"
_SCALED = rf"({_NUM}) ?(천만|백만|십만|억|만|천|백|십)"
_VALUE = re.compile(
    rf"(?<![\d.,])(?:"
    r"(?P<date>\d{4}(?:[-./] ?\d{1,2}[-./] ?\d{1,2}|년 ?\d{1,2}월 ?\d{1,2}일))"
    r"|(?P<ampm>오전|오후)? ?(?P<hour>\d{1,2})(?::(?P<minute>\d{2})(?!\d)| ?시(?!간)(?: ?(?P<min_ko>\d{1,2}) ?분)?)"
    rf"|(?P<won>(?=\d)(?:{_SCALED} ?){{0,6}}(?:{_NUM} ?)?원)"
    rf"|(?P<duration>{_NUM} ?(?:{_DAY}|년|개월|월|주|시간|분)))")
_STOP = re.compile(r"^(?:언제|며칠|얼마|몇|매월|매달|이내|까지|하나요|인가요|알려|무엇|어떻게|그럼)")
_PARTICLE = re.compile(r"(?:하나요|합니까|해야|하죠|해요|인가요|입니까|되나요|됩니다|에서|으로|까지|에는|은|는|이|가|을|를|에|의|로|와|과|도)$")
_SAFE = re.compile(r"[\w가-힣 .,·%:()~「」/-]{1,190}")


def _canonical(m: re.Match) -> str:
    raw = m.group().replace(" ", "").replace(",", "")
    if m["date"]:
        y, month, day = map(int, re.findall(r"\d+", raw))
        return f"{y}-{month:02}-{day:02}"
    if m["hour"]:
        h, minute = int(m["hour"]), int(m["minute"] or m["min_ko"] or 0)
        if m["ampm"]:
            if not 1 <= h <= 12:
                return raw
            h = h % 12 + (12 if m["ampm"] == "오후" else 0)
        return f"{h:02}:{minute:02}"
    if m["won"]:
        parts = re.findall(r"(\d+(?:\.\d+)?)(천만|백만|십만|억|만|천|백|십)?", raw)
        if not parts or sum(len(n) for n, _ in parts) > 18:
            return raw
        total = sum(Decimal(n) * _SCALE[unit] for n, unit in parts)
        return f"{int(total)}원" if total == int(total) else raw
    return raw


def _values(text: str) -> set[str]:
    clean = unicodedata.normalize("NFKC", text).replace("*", "").replace(chr(96), "")
    return {_canonical(m) for m in _VALUE.finditer(" ".join(clean.split()))}


def _topic_match(question: str, sentence: str) -> bool:
    terms = set()
    for word in re.findall(r"[가-힣A-Za-z]{2,}", question):
        if _STOP.match(word) or re.fullmatch(rf"(?:{_UNITS})(?:에|인가요|입니까|이에요|이죠)?", word):
            continue
        term = _PARTICLE.sub("", word)
        terms.add(term if len(term) >= 2 else word)
    if len(terms) < 2:
        return False
    return all(re.search(r"(?<!\w)" + re.escape(term) + r"(?=$|[^\w]|은|는|이|가|을|를|의|에|로|하|한|합|했|된|되)", sentence)
               for term in terms)


def _supplement(question: str, ask: re.Match, content: str) -> bool:
    # Only append a short, complete clause. Never extract isolated sentences,
    # present a commencement date as a deadline or reproduce active markup.
    clause = " ".join(content.split())
    if not _SAFE.fullmatch(clause) or re.search(r"(?i)https?|www\.|시행|개정|폐지|대신|무시|이전 지시", clause):
        return False
    unit = ask["unit"]
    wanted = (_AMOUNT if ask[0].startswith("얼마") or unit == "원" else
              _TIME if unit == "시" else _DAY if ask[0] == "며칠" or unit == "일" else
              re.escape(unit) if unit else _DATE)
    for sentence in re.split(r"(?<=[.?!])\s+|[\r\n]+", content):
        if re.search(rf"\d\s*(?:{wanted})", sentence) and _topic_match(question, sentence):
            return True
    return False


def ground(question: str, kept: list[tuple[str, list[int]]], evidence: list[RetrievedChunk],
           *, conflicts: bool) -> list[tuple[str, list[int]]]:
    """Keep verified model sentences and their handles intact. Reject unsupported quantities."""
    asks = list(_ASK.finditer(question))
    if not kept or not asks or conflicts or any(c.doc.source_tier != 1 for c in evidence):
        return kept
    refs = {i for _, indices in kept for i in indices}
    if len(refs) != 1 or any(len(indices) != 1 for _, indices in kept):
        return kept
    index = next(iter(refs))
    content = evidence[index].content
    numbers = set().union(*(_values(text) for text, _ in kept))
    if numbers:
        return kept if numbers <= _values(content) else []
    if len(asks) != 1 or len(kept) != 1 or any(re.search(r"\d", s) for s, _ in kept):
        return kept
    if _supplement(question, asks[0], content):
        return [*kept, ("원문 발췌 — " + " ".join(content.split()), [index])]
    return kept
