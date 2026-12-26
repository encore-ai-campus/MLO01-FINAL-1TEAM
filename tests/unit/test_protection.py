"""갈래(`Gate`)마다 볼 수 없어도 지나가는 사람과, 등급만 보는 함수(`rag_shared.policy.protection`)."""
from datetime import date
from uuid import UUID

import pytest

from rag_api.auth.context import AuthContext
from rag_api.knowledge_engine.acl import acl_predicate, authorization_scope, visible_predicate
from rag_api.knowledge_engine.types import RetrievalQuery
from rag_shared.policy.document_view import blocks, passes_outside
from rag_shared.policy.protection import Gate, denial_reason, derivable, withheld

A_HR = {"security_level": "A", "allowed_depts": ["HR"], "dept_owner": "HR"}


def person(role: str, dept: str | None, extra=(), status="ACTIVE") -> AuthContext:
    return AuthContext(principal_type="user", user_id=UUID(int=1), status=status, role=role, dept_code=dept, extra_depts=list(extra),
                       active_pack="it_service", snapshot_at="2026-12-26T00:00:00+09:00")


@pytest.mark.parametrize("role, dept, blocked", [
    ("ADMIN", "FIN", {Gate.HANDLE}), ("ADMIN", "HR", set()),
    ("DEPT_MANAGER", "FIN", {Gate.HANDLE, Gate.REVIEW, Gate.RECORD}), ("EMPLOYEE", "FIN", {Gate.HANDLE, Gate.REVIEW, Gate.RECORD}),
])
def test_who_passes_each_gate_for_an_outside_grade_a_document(role, dept, blocked):
    assert {gate for gate in (Gate.HANDLE, Gate.REVIEW, Gate.RECORD) if blocks(gate, person(role, dept), A_HR)} == blocked
    assert not any(blocks(gate, person(role, dept), A_HR | {"security_level": "B"}) for gate in (Gate.HANDLE, Gate.REVIEW, Gate.RECORD))


def test_the_owning_manager_outside_the_readers_sees_only_the_record():
    """소관 부서 관리자인데 허용 부서에 없음: 제목 · 상태만."""
    owned = A_HR | {"allowed_depts": ["OPS"]}
    manager = person("DEPT_MANAGER", "HR")
    assert [blocks(gate, manager, owned) for gate in (Gate.RECORD, Gate.REVIEW, Gate.HANDLE)] == [False, True, True]
    assert blocks(Gate.RECORD, person("EMPLOYEE", "HR"), owned) and blocks(Gate.RECORD, person("DEPT_MANAGER", "FIN", ["HR"]), owned)  # 겸직은 관리에 안 침


@pytest.mark.parametrize("dept", [None, ""])
def test_a_manager_without_a_department_owns_nothing(dept):
    """빈 주 부서와 빈 소관을 같다고 보면 부서를 모르는 관리자가 모든 부서의 A급을 지나감."""
    manager = person("DEPT_MANAGER", dept)
    assert not passes_outside(Gate.RECORD, manager) and not passes_outside(Gate.RECORD, manager, dept) and blocks(Gate.RECORD, manager, A_HR)


@pytest.mark.parametrize("gate", [Gate.READ, Gate.DERIVE])
def test_a_gate_without_passers_is_an_error_not_a_pass(gate):
    with pytest.raises(KeyError):
        passes_outside(gate, person("ADMIN", "HR"))
    for dept in ("HR", "FIN"):  # 소속 안팎, 등급과 상관없이
        for level in ("A", "B"):
            with pytest.raises(KeyError):
                blocks(gate, person("EMPLOYEE", dept), A_HR | {"security_level": level})


@pytest.mark.parametrize("gate", [Gate.HANDLE, Gate.REVIEW, Gate.RECORD])
@pytest.mark.parametrize("role", ["EMPLOYEE", "ADMIN"])
def test_a_search_condition_exists_only_for_reading_and_deriving(role, gate):
    who, day = person(role, "LGL"), date(2026, 12, 26)
    for make in (lambda: visible_predicate(who, ["base"], gate=gate), lambda: authorization_scope(who, ["base"], day, gate=gate)):
        with pytest.raises(ValueError):
            make()


def test_leaving_the_gate_out_is_an_error_not_reading():
    who, day = person("ADMIN", "HR"), date(2026, 12, 26)
    for call in (lambda: RetrievalQuery("질문"), lambda: visible_predicate(who, ["base"]), lambda: acl_predicate(who, ["base"], day)):
        with pytest.raises(TypeError, match="gate"):
            call()


def test_unknown_grades_are_not_derivable():
    assert [derivable(level) for level in ("A", "B", "C", "D", "Z", None)] == [False, True, True, True, False, False]
    assert [withheld(level) for level in ("A", "B", "Z", None)] == [True, False, False, False]
    assert [denial_reason(*levels) for levels in (("B", "A"), ("A", "C"), ("B", "C"))] == ["grade_a_denied", "grade_a_denied", "dept_forbidden"]
