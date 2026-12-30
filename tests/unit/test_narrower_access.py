"""되돌리기 · 되살리기가 남길 열람 값: 문서의 지금 값과 그 판 머리말 가운데 더 좁은 쪽(`policy.narrower_access`)."""
import itertools
from pathlib import Path
from uuid import UUID

import pytest

from rag_shared.policy import GRADE_A, approval_scope_fits, keeps_access, narrower_access, restored_access, version_scope
from rag_shared.source_check import SECURITY_LEVELS, _dept_list, _grade_fits_depts, _one_of

SCOPES = [(level, list(depts)) for level in "AB" for depts in (["HR"], ["LGL"], ["HR", "LGL"], ["LGL", "FIN"], ["HR", "LGL", "FIN"])] + [
    ("C", ["ALL_EMP"]), ("D", ["PUBLIC"])]
HEAD = {"security_level": "B", "allowed_depts": ["HR"]}


def _doc(level, depts, shown=False):
    return {"security_level": level, "allowed_depts": depts, "is_discoverable": shown}


def _readers(level, depts) -> set:
    """이 열람 값이면 볼 수 있는 사람(역할, 부서). 정책 함수를 쓰지 않고 규칙을 따로 적음: 손님은 D 만, ADMIN 은 소속 밖 A급만 못 봄."""
    people = set(itertools.product(("EMPLOYEE", "ADMIN"), ("HR", "LGL", "FIN", "COMMON"))) | {("GUEST", None)}
    return {(role, dept) for role, dept in people if level == "D" or role != "GUEST" and (
        level == "C" or dept in depts or role == "ADMIN" and level != "A")}


@pytest.mark.parametrize("now, then", list(itertools.product(SCOPES, SCOPES)))
def test_the_result_is_never_wider_than_either_side(now, then):
    for shown in (False, True) if now[0] == "B" else (False,):
        after = narrower_access(_doc(*now, shown), dict(zip(("security_level", "allowed_depts"), then)))
        common = _readers(*now) & _readers(*then)
        if after is None:
            assert "PUBLIC" not in now[1] + then[1] and "ALL_EMP" not in now[1] + then[1] and set(now[1]).isdisjoint(then[1])
            continue
        level, depts = after["security_level"], after["allowed_depts"]
        assert _readers(level, depts) <= common and version_scope(after) == (level, depts)
        assert {p for p in common if p[0] == "EMPLOYEE"} <= _readers(level, depts)  # 두 값이 모두 열어 둔 직원은 그대로 봄
        assert after["is_discoverable"] is (shown and level == "B")


@pytest.mark.parametrize("now, then, after", [
    (("B", ["HR", "LGL"]), ("A", ["HR"]), ("A", ["HR"])),
    (("B", ["HR"]), ("C", ["ALL_EMP"]), ("B", ["HR"])),
    (("D", ["PUBLIC"]), ("C", ["ALL_EMP"]), ("C", ["ALL_EMP"])),
    (("C", ["ALL_EMP"]), ("D", ["PUBLIC"]), ("C", ["ALL_EMP"])),
    (("A", ["LGL", "HR"]), ("B", ["HR", "FIN", "LGL"]), ("A", ["LGL", "HR"])),  # 부서 차례는 문서의 것
    (("B", ["HR"]), ("B", ["LGL"]), None),
])
def test_examples(now, then, after):
    got = narrower_access(_doc(*now), dict(zip(("security_level", "allowed_depts"), then)))
    assert (got and (got["security_level"], got["allowed_depts"])) == after


@pytest.mark.parametrize("change", [
    {"security_level": None}, {"security_level": "Z"}, {"security_level": ["A"]}, {"allowed_depts": None}, {"allowed_depts": []},
    {"allowed_depts": "HR"}, {"allowed_depts": [7]}, {"allowed_depts": [" "]}, {"allowed_depts": ["ALL_EMP"]}, {"security_level": "C"},
])
def test_a_header_whose_access_cannot_be_read_is_never_restored(change):
    head = HEAD | change
    assert version_scope(head) is None and narrower_access(_doc("D", ["PUBLIC"]), head) is None
    assert version_scope({k: v for k, v in head.items() if v is not None}) is None


def test_only_reactivating_the_version_published_last_keeps_the_present_access():
    last, other = UUID(int=1), UUID(int=2)
    doc = _doc("B", ["HR", "LGL"], True) | {"last_published_version_id": last}
    now, head = _doc("B", ["HR", "LGL"], True), {"doc_id": "D-1", "security_level": "A", "allowed_depts": ["HR"]}
    narrow = _doc("A", ["HR"])
    assert restored_access("reactivate", doc, last, head) == now and keeps_access("reactivate", doc, last, head)
    for kind, of, vid in (("rollback", doc, last), ("reactivate", doc, other), ("reactivate", doc | {"last_published_version_id": None}, last), ("reactivate", now, last)):
        assert restored_access(kind, of, vid, head) == narrow and not keeps_access(kind, of, vid, head)
    # 머리말에 등급 · 부서만 없으면 그 판은 되살리고, 머리말이 통째로 없으면 되살리지 않음
    assert restored_access("reactivate", doc, last, {"doc_id": "D-1"}) == now
    assert restored_access("reactivate", doc, other, {"doc_id": "D-1"}) is None and restored_access("reactivate", doc, last, {}) is None


def _old_approval_scope_fits(doc: Mapping[str, Any], head: Mapping[str, Any]) -> bool:
    """다시 쓰기 전의 식 그대로."""
    pending, published = head.get("allowed_depts"), doc.get("allowed_depts")
    if not (_dept_list(pending) and _dept_list(published)):
        return False
    level, current = head.get("security_level"), doc.get("security_level")
    if not (_one_of(level, SECURITY_LEVELS) and _one_of(current, SECURITY_LEVELS)):
        return False
    if not (_grade_fits_depts(level, pending) and _grade_fits_depts(current, published)):
        return False
    if level == "D":
        return True
    if level == "C":
        return current != "D"
    return current in (GRADE_A, level) and set(published).issubset(pending)


def test_approval_uses_the_same_rule_with_the_same_answers_as_before():
    """문서 값과 머리말 값의 모든 짝(읽을 수 없는 값 포함)."""
    levels = ["A", "B", "C", "D", "Z", "a", "", " A", None, 1, ["A"], ("A",)]
    depts = [["HR"], ["LGL"], ["HR", "LGL"], ["LGL", "HR"], ["HR", "HR"], ["HR", "LGL", "FIN"], ["FIN"], ["ALL_EMP"], ["PUBLIC"], ["PUBLIC", "ALL_EMP"],
             ["ALL_EMP", "HR"], ["HR", "PUBLIC"], ["PUBLIC", "PUBLIC"], [], None, "HR", ("HR",), {"HR"}, [""], ["HR", " "], [7], ["HR", None], [["HR"]], 0]
    sides = [{"security_level": lv, "allowed_depts": ds} for lv, ds in itertools.product(levels, depts)] + [{}, {"security_level": "B"}, {"allowed_depts": ["HR"]}]
    fits = 0
    for doc, head in itertools.product(sides, sides):
        want = _old_approval_scope_fits(doc, head)
        assert approval_scope_fits(doc, head) is want, (doc, head)
        fits += want
    assert len(sides) ** 2 > 80_000 and fits == 100


def test_only_going_back_to_an_old_version_calls_the_database_function():
    """승인 · 게시 · 팩 설치는 문서의 열람 값을 바꾸지 않음."""
    apps = Path(__file__).parents[2] / "apps"
    callers = [p.relative_to(apps).as_posix() for p in apps.rglob("*.py") if "SELECT public.fn_narrow_document_access(" in p.read_text(encoding="utf-8")]
    assert callers == ["rag_pipeline/worker_restore.py"]
    worker = (apps / callers[0]).read_text(encoding="utf-8")
    assert worker.count("fn_narrow_document_access(") == 1 and "narrow_access(" not in worker.split("async def finish_approve(")[1].split("async def finish_restore(")[0]
