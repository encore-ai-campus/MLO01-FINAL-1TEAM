"""질의 확장 개념의 조건(경계 계약 2.7, rag_shared.concept_access) — 함수 단위."""
from dataclasses import dataclass, replace

import pytest

from rag_shared.concept_access import usable_concept
from rag_shared.policy.document_view import Viewer


@dataclass(frozen=True)
class C:
    security_level: str
    allowed_depts: tuple[str, ...]
    status: str = "approved"
    is_active: bool = True


A, B, CC, D = C("A", ("HR",)), C("B", ("HR",)), C("C", ("ALL_EMP",)), C("D", ("PUBLIC",))
VIEWERS = {  # HR 의 A급이 열리는 사람에게도 A급 개념은 쓰지 않음
    "비로그인·승인 전": Viewer(("PUBLIC",), ()),
    "FIN 직원": Viewer(("PUBLIC", "ALL_EMP", "FIN"), ()),
    "HR 직원": Viewer(("PUBLIC", "ALL_EMP", "HR"), ("HR",)),
    "FIN 소속·HR 겸직": Viewer(("PUBLIC", "ALL_EMP", "FIN", "HR"), ("FIN", "HR")),
    "ADMIN": Viewer(None, ("HR",)),
}
EXPECTED = {"비로그인·승인 전": "D", "FIN 직원": "CD", "HR 직원": "BCD", "FIN 소속·HR 겸직": "BCD", "ADMIN": "BCD"}


@pytest.mark.parametrize("who", VIEWERS)
def test_levels_by_viewer(who):
    used = "".join(c.security_level for c in (A, B, CC, D) if usable_concept(c, VIEWERS[who]))
    assert used == EXPECTED[who]


@pytest.mark.parametrize("concept", [replace(CC, status="candidate"), replace(CC, status="revoked"), replace(CC, is_active=False),
                                     replace(A, allowed_depts=("PUBLIC",)), C("E", ("PUBLIC",))])
def test_not_approved_inactive_or_not_bcd_is_never_used(concept):
    assert not any(usable_concept(concept, v) for v in VIEWERS.values())


@pytest.mark.parametrize("status", ["approved", "candidate"])
@pytest.mark.parametrize("is_active", [True, False])
@pytest.mark.parametrize("level", ["A", "B", "D", "E"])
@pytest.mark.parametrize("depts", [("HR",), ("PUBLIC",), ()])
@pytest.mark.parametrize("visible", [None, ("PUBLIC",), ()])
def test_truth_table_of_five_conditions(status, is_active, level, depts, visible):
    """다섯 조건(상태 · 활성 · 등급 · 열람 집합 None · 부서 겹침)의 모든 조합 — 결과는 늘 bool."""
    want = (status == "approved" and is_active and level in ("B", "C", "D")
            and (visible is None or bool(set(depts) & set(visible))))
    assert usable_concept(C(level, depts, status, is_active), Viewer(visible, ("HR", "PUBLIC"))) is want


class _Trap:
    """적은 속성만 있음. 그 밖의 속성을 읽으면 실패 — 앞 조건이 거짓이면 뒤 조건을 읽지 않는지 봄."""

    def __init__(self, **known):
        self.__dict__.update(known)

    def __getattr__(self, name):
        if name.startswith("__"):  # pytest 가 매개변수 이름을 지을 때 읽는 dunder
            raise AttributeError(name)
        raise AssertionError(f"{name} 를 읽음")


@pytest.mark.parametrize("concept, visible, want", [
    (_Trap(status="candidate"), ("PUBLIC",), False),
    (_Trap(status="approved", is_active=False), ("PUBLIC",), False),
    (_Trap(status="approved", is_active=True, security_level="A"), ("PUBLIC",), False),
])
def test_later_conditions_are_not_read_when_an_earlier_one_decides(concept, visible, want):
    assert usable_concept(concept, Viewer(visible, ())) is want
