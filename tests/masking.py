"""고른 종류만 찾아 이름표로 적은 글: 무엇이 어디서 걸리는지를 보는 시험이 씀. 앱이 가린 글은 `●`(`cleanse.hide`)."""
from collections.abc import Collection

from rag_shared.cleanse import Bars, find_pii, labelled, without_format_characters


def mask_kinds(text: str, kinds: Collection[str], titles: tuple[str, ...] = ()) -> tuple[str, dict[str, int]]:
    """(이름표로 적은 글, 종류별 건수)."""
    text = without_format_characters(text)
    found = find_pii(text, Bars(titles), kinds)
    return labelled(text, found), {kind: sum(one.kind == kind for one in found) for kind in kinds}
