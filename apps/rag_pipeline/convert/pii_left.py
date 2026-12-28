"""가린 뒤에도 남은 번호를 한 번 더 찾음. 고치지 않고 종류와 개수만 경고해 검수자가 거르게 함.

가리기(`cleanse.mask_pii`)는 글의 모양을 보므로, 변환하며 번호 사이에 빈칸 · 줄바꿈 · 표의 칸이 끼면 놓칩니다.
"""
import re
from collections.abc import Iterable

from rag_pipeline.convert.errors import Notices
from rag_shared.cleanse import _DASHES, LABELS, mask_pii

KINDS = tuple(kind for kind in LABELS if kind != "salary")  # 급여는 문장의 뜻으로 가려서, 빈칸을 빼면 판정할 수 없음
_NAMES = {kind: f"PII_{kind.upper()}" for kind in KINDS}  # 종류 → 경고 이름
_GAP = re.compile(r"[\s|]+")
_SPLIT = rf"[\s|{_DASHES}]*"
# 숫자만 이어졌거나, 하이픈이 칸의 가장자리에 붙은 꼴. 문서 번호 · 금액과 헷갈려 본문을 가릴 때는 보지 않고 여기서만 봄
_BARE = {
    "phone_number": rf"01[016-9]{_SPLIT}\d{{3,4}}{_SPLIT}\d{{4}}",
    "resident_registration_number": rf"\d{{2}}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01]){_SPLIT}[1-8]\d{{6}}",
}
# 앞뒤로 숫자가 바로, 또는 하이픈으로 이어지면 더 긴 문서 번호의 일부
_BARE_NUMBER = {kind: re.compile(rf"(?<!\d)(?<!\d[{_DASHES}]){shape}(?![{_DASHES}]?\d)") for kind, shape in _BARE.items()}


def note_pii_left(masked: str, notices: Notices) -> None:
    """`masked` 는 가린 본문. 같은 번호가 두 길로 보여도 한 번만 셈."""
    joined = _GAP.sub("", masked)
    found = dict(mask_pii(joined, KINDS)[1])
    for kind, number in _BARE_NUMBER.items():  # 표의 첫 칸이 연번이면 붙인 글에서는 앞의 숫자와 이어져 안 보임
        found[kind] = max(found[kind], len(number.findall(joined)), len(number.findall(masked)))
    for kind, count in found.items():
        notices.add(_NAMES[kind], count)


def left_codes(title: str, masked: str) -> tuple[str, ...]:
    """제목과 가린 본문에 남은 번호의 경고만."""
    notices = Notices()
    for text in (title, masked):
        note_pii_left(text, notices)
    return notices.codes()


def kinds_left(warnings: Iterable[str]) -> set[str]:
    """판의 경고(`WARN:CONVERT_<이름>:<개수>`)가 말하는, 가린 뒤에도 남은 번호의 종류."""
    told = {warning.split(":")[1] for warning in warnings}
    return {kind for kind, name in _NAMES.items() if f"CONVERT_{name}" in told}
