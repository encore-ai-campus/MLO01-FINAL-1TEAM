"""질의 확장 개념의 조건(경계 계약 2.7, rag_shared.concept_access) — 함수 단위."""
from dataclasses import dataclass, replace

import pytest

from rag_shared.concept_access import usable_concept


@dataclass(frozen=True)
class C:
    security_level: str
    allowed_depts: tuple[str, ...]
    status: str = "approved"
    is_active: bool = True


A, B, CC, D = C("A", ("HR",)), C("B", ("HR",)), C("C", ("ALL_EMP",)), C("D", ("PUBLIC",))
SETS = {  # acl.visible_set 이 주는 열람 집합
    "비로그인·승인 전": ["PUBLIC"],
    "FIN 직원": ["PUBLIC", "ALL_EMP", "FIN"],
    "HR 직원": ["PUBLIC", "ALL_EMP", "HR"],
    "FIN 소속·HR 겸직": ["PUBLIC", "ALL_EMP", "FIN", "HR"],
    "ADMIN": None,
}
EXPECTED = {"비로그인·승인 전": "D", "FIN 직원": "CD", "HR 직원": "BCD", "FIN 소속·HR 겸직": "BCD", "ADMIN": "BCD"}


@pytest.mark.parametrize("who", SETS)
def test_levels_by_visible_set(who):
    used = "".join(c.security_level for c in (A, B, CC, D) if usable_concept(c, SETS[who]))
    assert used == EXPECTED[who]


@pytest.mark.parametrize("concept", [replace(CC, status="candidate"), replace(CC, status="revoked"), replace(CC, is_active=False),
                                     replace(A, allowed_depts=("PUBLIC",)), C("E", ("PUBLIC",))])
def test_not_approved_inactive_or_not_bcd_is_never_used(concept):
    assert not any(usable_concept(concept, s) for s in SETS.values())
