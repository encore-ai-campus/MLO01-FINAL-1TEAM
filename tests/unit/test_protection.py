"""갈래(`Gate`)마다 볼 수 없어도 지나가는 사람과, 등급만 보는 함수(`rag_shared.policy.protection`)."""
from datetime import date
from uuid import UUID

import pytest

from readers import default_reader
from rag_api.auth.context import AuthContext
from rag_api.knowledge_engine.acl import acl_predicate, authorization_scope, visible_predicate
from rag_api.knowledge_engine.types import RetrievalQuery
from rag_shared.policy.document_view import blocks, passes_unseen
from rag_shared.policy.protection import Gate, denial_reason, derivable, withheld
from rag_shared.policy_settings import DEFAULTS

A_HR = {"security_level": "A", "allowed_depts": ["HR"], "dept_owner": "HR"}
GATES = (Gate.HANDLE, Gate.CREATE, Gate.REVIEW, Gate.RECORD)


def person(role: str, dept: str | None, extra=(), status="ACTIVE") -> AuthContext:
    return AuthContext(principal_type="user", user_id=UUID(int=1), status=status, role=role, dept_code=dept, extra_depts=list(extra),
                       active_pack="it_service", snapshot_at="2026-12-26T00:00:00+09:00")


@pytest.mark.parametrize("role, blocked", [("ADMIN", {Gate.HANDLE}), ("DEPT_MANAGER", {Gate.HANDLE, Gate.REVIEW, Gate.RECORD}), ("EMPLOYEE", {Gate.HANDLE, Gate.REVIEW, Gate.RECORD})])
def test_who_passes_each_gate_without_seeing_the_document(role, blocked):
    """소관 부서 관리자도 열람 부서에 없으면 막힘(19차 39줄). 새 문서에는 숨길 것이 없음."""
    hidden = A_HR | {"allowed_depts": ["LGL"]}  # 모두 인사팀, 문서도 인사팀 소관
    assert {gate for gate in GATES if blocks(gate, default_reader(person(role, "HR")), hidden)} == blocked
    assert {gate for gate in GATES if blocks(gate, default_reader(person(role, "HR")), hidden | {"security_level": "B"})} == (blocked if role != "ADMIN" else set())
    assert not any(blocks(gate, default_reader(person(role, "HR")), {"security_level": "C", "allowed_depts": ["ALL_EMP"]}) for gate in GATES)


@pytest.mark.parametrize("dept", [None, ""])
def test_a_manager_without_a_department_sees_nothing_of_a_department(dept):
    for depts in (["HR"], [""]):
        assert blocks(Gate.RECORD, default_reader(person("DEPT_MANAGER", dept)), A_HR | {"allowed_depts": depts})


@pytest.mark.parametrize("gate", [Gate.READ, Gate.DERIVE])
def test_a_gate_without_passers_is_an_error_not_a_pass(gate):
    with pytest.raises(KeyError):
        passes_unseen(gate, default_reader(person("ADMIN", "HR")))
    for dept in ("HR", "FIN"):  # 소속 안팎, 등급과 상관없이
        for level in ("A", "B"):
            with pytest.raises(KeyError):
                blocks(gate, default_reader(person("EMPLOYEE", dept)), A_HR | {"security_level": level})


@pytest.mark.parametrize("gate", [Gate.HANDLE, Gate.REVIEW, Gate.RECORD])
@pytest.mark.parametrize("role", ["EMPLOYEE", "ADMIN"])
def test_a_search_condition_exists_only_for_reading_and_deriving(role, gate):
    who, day = person(role, "LGL"), date(2026, 12, 26)
    for make in (lambda: visible_predicate(default_reader(who), ["base"], gate=gate), lambda: authorization_scope(default_reader(who), ["base"], day, gate=gate)):
        with pytest.raises(ValueError):
            make()


def test_leaving_the_gate_out_is_an_error_not_reading():
    who, day = person("ADMIN", "HR"), date(2026, 12, 26)
    for call in (lambda: RetrievalQuery("질문", tuning=DEFAULTS["search_tuning"]), lambda: visible_predicate(default_reader(who), ["base"]), lambda: acl_predicate(default_reader(who), ["base"], day)):
        with pytest.raises(TypeError, match="gate"):
            call()


def test_unknown_grades_are_not_derivable():
    assert [derivable(level) for level in ("A", "B", "C", "D", "Z", None)] == [False, True, True, True, False, False]
    assert [withheld(level) for level in ("A", "B", "Z", None)] == [True, False, False, False]
    assert [denial_reason(*levels) for levels in (("B", "A"), ("A", "C"), ("B", "C"))] == ["grade_a_denied", "grade_a_denied", "dept_forbidden"]
