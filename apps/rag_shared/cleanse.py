"""본문 정제(W1-R4-03A 4.4)와 개인정보 마스킹(4.3, 경계 계약 5.5).

순서: 내용 해시(version_header.content_hash) → cleanse → mask_pii. 해시는 정제 전 본문으로 내고, 마스킹 규칙은 정제가
반각으로 바꾼 글자를 봅니다. 마스킹은 사내 문서·사규 빌더 경로만 씁니다(데이터 팩·법령은 하지 않음).
"""
import re
import unicodedata
from collections.abc import Collection, Iterable, Iterator
from typing import NamedTuple

from rag_shared.person_names import people
from rag_shared.pii_rules import Written, matches, matches_closed_up
from rag_shared.salary import Pay, pay_scores

# --- 정제 ---

_HALFWIDTH = str.maketrans({**{chr(0xFF10 + i): str(i) for i in range(10)}, "－": "-", "（": "(", "）": ")"})
_TRAILING = re.compile(r"(?<![ \t])[ \t]+$", re.M)  # 이어진 공백의 처음에서만 찾음: 가운데마다 다시 찾으면 길이의 제곱만큼 걸림
_BLANK_RUN = re.compile(r"\n{4,}")  # 빈 줄 3개 이상


def _replace(text: str, edits: Iterable[tuple[int, int, str]], offsets: list[int] | None) -> str:
    """앞에서부터 `(시작, 끝, 새 글)`. `offsets` 는 글자마다 원래 자리이고 함께 고침."""
    parts = []
    positions = []
    prev = 0
    for start, end, new in edits:
        parts.extend((text[prev:start], new))
        if offsets is not None:
            positions.extend(offsets[prev:start])
            positions.extend([offsets[start]] * len(new))
        prev = end
    if not parts:
        return text
    if offsets is not None:
        offsets[:] = positions + offsets[prev:]
    return "".join(parts) + text[prev:]


def _rewrite(text: str, spans: Iterable[tuple[int, int]], label: str, offsets: list[int] | None) -> str:
    return _replace(text, ((start, end, label) for start, end in spans), offsets)


def _comments(text: str) -> Iterable[tuple[int, int]]:
    """HTML 주석의 위치. 닫는 표시가 더 없으면 멈춤(여는 표시마다 끝까지 찾지 않게 정규식을 쓰지 않음)."""
    at = 0
    while (start := text.find("<!--", at)) >= 0 and (end := text.find("-->", start + 4)) >= 0:
        at = end + 3
        yield start, at


def _open_comments(text: str) -> str:
    """주석의 여닫는 표시를 같은 길이의 공백으로 바꿔 안의 글이 드러나게 함."""
    chars = list(text)
    for start, end in _comments(text):
        chars[start:start + 4], chars[end - 3:end] = "    ", "   "
    return "".join(chars).replace("<!--", "    ")


def _cleanse(text: str, offsets: list[int] | None = None) -> str:
    text = text.translate(_HALFWIDTH)  # 길이는 그대로
    text = _rewrite(text, _comments(text), "", offsets)
    for pattern, keep in ((_TRAILING, 0), (_BLANK_RUN, 3)):
        text = _rewrite(text, ((m.start() + keep, m.end()) for m in pattern.finditer(text)), "", offsets)
    return text


def cleanse(body: str) -> str:
    """NFC, 전각 숫자·하이픈·괄호 → 반각, HTML 주석 삭제, 줄 끝 공백 삭제, 빈 줄 3개 이상 → 2개.
    BOM·줄바꿈은 원본을 읽을 때 이미 맞춘 값을 받습니다(4.1)."""
    return _cleanse(unicodedata.normalize("NFC", body))


# --- 개인정보 찾기와 가리기 ---

_LETTER = re.compile(r"[^\s|-]", re.A)  # 빈칸은 ASCII 의 것만: DB 의 규칙과 같게(증분 20261231_13)
LABELS = {  # 종류와, 찾는 동안 그 자리에 넣어 두는 이름표(전에 저장된 글에도 남아 있음). 순서가 적용 순서: 묶음이 긴 번호부터(4.3)
    "resident_registration_number": "[주민번호]",  # 외국인등록번호 포함
    "driver_license_number": "[운전면허번호]",
    "card_number": "[카드번호]",
    "account_number": "[계좌번호]",
    "passport_number": "[여권번호]",
    "phone_number": "[연락처]",
    "salary": "[급여]",
}
DEFAULT_PII_TYPES = tuple(LABELS)
NUMBERS = tuple(kind for kind in LABELS if kind != "salary")
# 막을 종류의 기본값 출처(input_pii_policy 모델 기본값). 판정은 설정 값을 인자로 받음(정책 설정화 계획 1.1 C5)
PII_BLOCK = frozenset({"resident_registration_number", "passport_number", "driver_license_number",
                       "card_number", "account_number"})


SURE = 0.4  # 이 점수부터는 저절로 가려도 되고(`Bars.least` 의 기본값), 빈칸 · 칸으로 갈라진 번호도 봄


class Bars(NamedTuple):
    """몇 점부터 걸린 것으로 볼지(설정 `input_pii_policy`)."""
    titles: tuple[str, ...] = ()  # 회사가 더한 직함
    least: float = SURE  # 번호
    pay: float = 0.7  # 급여


class _Wanted(NamedTuple):
    kinds: tuple[str, ...]  # `LABELS` 의 순서
    bars: Bars


class Finding(NamedTuple):
    """걸린 자리 하나. 값은 담지 않음."""
    kind: str
    start: int
    end: int
    score: float


def _format_characters(text: str) -> Iterable[tuple[int, int]]:
    """형식 문자(Cf)의 자리. 보이지 않아 번호 사이에 끼면 규칙을 빠져나감."""
    if text.isascii() or not any(unicodedata.category(ch) == "Cf" for ch in set(text)):
        return ()
    return ((i, i + 1) for i, ch in enumerate(text) if unicodedata.category(ch) == "Cf")


def without_format_characters(text: str) -> str:
    return _rewrite(text, _format_characters(text), "", None)


def _look(text: str, wanted: _Wanted, offsets: list[int]) -> list[Finding]:
    """`LABELS` 의 순서로 찾고, 찾은 자리는 이름표로 바꿔 뒤 규칙이 다시 잡지 않게 함. 자리는 `offsets` 로 되돌린 것."""
    found = []
    text = _rewrite(text, _format_characters(text), "", offsets)
    for kind in wanted.kinds:
        spans = _salary(text, wanted.bars) if kind == "salary" else [*matches(text, kind, wanted.bars.least)]
        found += [Finding(kind, offsets[start], offsets[end - 1] + 1, score) for start, end, score in spans]
        text = _rewrite(text, (span[:2] for span in spans), LABELS[kind], offsets)
    return found if wanted.bars.least < SURE else [*found, *_split_numbers(text, wanted, offsets)]


def _salary(text: str, bars: Bars) -> list[Pay]:
    return [one for one in pay_scores("", text, people(bars.titles))[1] if one.score >= bars.pay]


_GAPS = re.compile(r"[\s|]+")
_NON_GAPS = re.compile(r"[^\s|]+")


def _split_numbers(text: str, wanted: _Wanted, offsets: list[int]) -> Iterator[Finding]:
    """빈칸 · 줄 · 표의 칸으로 갈라진 번호를 첫 숫자부터 끝 숫자까지 한 건으로. `text` 는 이어진 번호를 이름표로 바꾼 글."""
    numbers = tuple(filter(NUMBERS.__contains__, wanted.kinds))  # 급여는 문장의 뜻으로 보아 빈칸을 빼면 판정할 수 없음
    if not numbers or (closed := _GAPS.sub("", text)) == text:
        return
    places = [i for m in _NON_GAPS.finditer(text) for i in range(*m.span())]
    written = Written(text, places)
    for kind in numbers:
        spans = [one for one in matches_closed_up(closed, kind, written, wanted.bars.least) if places[one.end - 1] - places[one.start] >= one.end - one.start]  # 갈라지지 않은 것은 위에서 이미 봄
        yield from (Finding(kind, offsets[places[start]], offsets[places[end - 1]] + 1, score) for start, end, score in spans)
        closed = _rewrite(closed, (span[:2] for span in spans), LABELS[kind], places)


_RANK = {kind: i for i, kind in enumerate(LABELS)}


def _merged(found: Iterable[Finding]) -> list[Finding]:
    """정제본에서 이어진 값은 중간 주석까지. 두 탐지 결과가 겹치면 한 건(우선순위가 높은 종류를 유지)."""
    merged: list[Finding] = []
    for one in sorted(found, key=lambda one: (one.start, -one.end)):
        if merged and one.start < merged[-1].end:
            prev = merged[-1]
            kind = one.kind if _RANK[one.kind] < _RANK[prev.kind] else prev.kind
            merged[-1] = prev._replace(kind=kind, end=max(one.end, prev.end), score=max(one.score, prev.score))
        else:
            merged.append(one)
    return merged


def _find_all(text: str, bars: Bars, kinds: Collection[str]) -> list[Finding]:
    if unknown := set(kinds) - set(LABELS):
        raise ValueError(f"모르는 개인정보 종류: {sorted(unknown)}")
    wanted = _Wanted(tuple(kind for kind in LABELS if kind in kinds), bars._replace(least=max(bars.least, SURE)))
    found = _find_raw(text, wanted)
    if bars.least >= SURE:
        return found
    numbers = _Wanted(tuple(kind for kind in wanted.kinds if kind in NUMBERS), bars)
    return [*found, *_find_raw(hide(text, _merged(found)), numbers)]


def find_pii(text: str, bars: Bars = Bars(), kinds: Collection[str] = DEFAULT_PII_TYPES) -> list[Finding]:
    """걸린 자리를 앞에서부터. 자리는 받은 글의 것이고 글은 바꾸지 않음. 가리거나 검수로 보내는 것은 부르는 쪽.
    `SURE` 부터인 것을 먼저 찾고, 기준이 더 낮으면 나머지 글에서만 이어진 번호를 다시 봄: 낮은 점수가 높은 점수의 자리를 덮지 않게."""
    return _merged(_find_all(text, bars, kinds))


def _rerun_wanted(text: str, cleaned: str, wanted: _Wanted, found: list[Finding]) -> _Wanted | None:
    if cleaned != text.rstrip() or found:
        return wanted
    return wanted._replace(kinds=("salary",)) if "salary" in wanted.kinds else None


def _find_raw(text: str, wanted: _Wanted) -> list[Finding]:
    offsets = list(range(len(text)))
    clean_offsets = offsets.copy()
    found = _look(text, wanted, offsets.copy())
    if (cleaned := _cleanse(text, clean_offsets)) != text and (rerun := _rerun_wanted(text, cleaned, wanted, found)):
        found += _look(cleaned, rerun, clean_offsets)
    if "<!--" in text:  # 구분자의 '-'가 인접 번호를 끊지 않도록 닫히지 않은 시작 구분자도 공백으로 봄
        found += _look(_open_comments(text.translate(_HALFWIDTH)), wanted, offsets)
    return found


def labelled(text: str, found: Iterable[Finding], offsets: list[int] | None = None) -> str:
    """걸린 자리를 이름표로 바꾼 글. 급여를 찾는 쪽(`salary`)이 읽음: 이름표의 말도 급여를 말하는 글로 봄. 밖으로 내지 않음."""
    return _replace(text, ((one.start, one.end, LABELS[one.kind]) for one in found), offsets)


def hide(text: str, found: Iterable[Finding]) -> str:
    """걸린 자리의 글자마다 `●`. 빈칸 · 줄바꿈 · `|` · `-` 는 두어 길이와 줄이 그대로(경계 계약 5.5). 반려한 판은 DB 트리거 `fn_hide_rejected_text` 가 같은 모양으로 가림."""
    return _replace(text, ((one.start, one.end, _LETTER.sub("●", text[one.start:one.end])) for one in found), None)


def mask_pii(body: str, bars: Bars = Bars()) -> tuple[str, dict[str, int]]:
    """(마스킹한 본문, 종류별 건수)."""
    body = without_format_characters(body)
    found = find_pii(body, bars)
    return hide(body, found), {kind: sum(one.kind == kind for one in found) for kind in LABELS}


def reason_pii(text: str, block: Collection[str], bars: Bars) -> tuple[str, list[str], list[str]]:
    """업로드 사유의 기존 정제 후 마스킹과 차단 분류. `block` 은 막을 종류(설정 `input_pii_policy.block_types`)."""
    masked, counts = mask_pii(cleanse(text), bars)
    found = [kind for kind, n in counts.items() if n]
    return masked, [kind for kind in found if kind in block], [kind for kind in found if kind not in block]


def protect_pii(text: str, block: Collection[str], bars: Bars) -> tuple[str, list[str], bool]:
    """신고의 NFC 본문과 정제본을 검사하고, 원문에서 해당 구간만 가림. `block` 은 막을 종류(설정 `input_pii_policy.block_types`)."""
    text, blocked, hidden = _protect(text, block, bars)
    return text, blocked, bool(hidden)


def hide_pii(text: str, bars: Bars) -> tuple[str, list[str]]:
    """`protect_pii` 와 같되 막지 않고 모든 종류를 가림. (가린 글, 가린 종류)."""
    text, _, hidden = _protect(text, (), bars)
    return text, hidden


def _protect(text: str, block: Collection[str], bars: Bars) -> tuple[str, list[str], list[str]]:
    """(가린 글, 막을 종류, 가린 종류). 막을 종류가 있으면 거기서 멈춤."""
    hidden: set[str] = set()
    while True:
        raw = _find_all(text, bars, DEFAULT_PII_TYPES)
        kinds = {one.kind for one in raw}
        blocked = [kind for kind in LABELS if kind in block and kind in kinds]
        if blocked or not raw:
            return text, blocked, [kind for kind in LABELS if kind in hidden]
        # 앞의 것을 가려야 드러나는 번호까지 확인. 매 회차 탐지된 숫자는 제거됨.
        text = hide(text, _merged(raw))
        hidden |= kinds
