"""고른 종류만 가린 글: 종류마다의 규칙을 따로 보는 시험이 씀. 앱은 늘 모든 종류를 봄(`cleanse.mask_pii`)."""
from collections.abc import Collection

from rag_shared.cleanse import find_pii, hide, without_format_characters


def mask_kinds(text: str, kinds: Collection[str], titles: tuple[str, ...] = ()) -> tuple[str, dict[str, int]]:
    """(가린 글, 종류별 건수)."""
    text = without_format_characters(text)
    found = find_pii(text, titles, kinds)
    return hide(text, found), {kind: sum(one.kind == kind for one in found) for kind in kinds}
