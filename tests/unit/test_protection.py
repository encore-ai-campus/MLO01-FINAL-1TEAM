"""핵심 보호 묶음(`rag_shared.policy.protection`): 갈래 표, 전사 열람 대상을 채운 시험용 묶음에서 읽기(ⓐ1)만 넓어지는지."""
import itertools
import json
from datetime import date
from uuid import UUID

import pytest
from test_protection_before import FIXTURE, HEADS, snapshot

from rag_api.adapters.rest.deps import require_doc_admin
from rag_api.auth.context import AuthContext
from rag_api.documents.admin.markdown import _denied_reason
from rag_api.feedback import export, review
from rag_api.knowledge_engine.acl import acl_predicate, authorization_scope, usable_concepts, visible_predicate, visible_set
from rag_api.knowledge_engine.types import RetrievalQuery
from rag_api.search.archive import body_start
from rag_api.settings.ontology import Concept
from rag_shared.errors import ApiError
from rag_shared.policy import protection
from rag_shared.policy.protection import (Gate, Protection, blocks, denial_reason, derivable, derive_shield, own_shield, passes_outside,
                                          read_shield, withheld)

A_HR = {"security_level": "A", "allowed_depts": ["HR"], "dept_owner": "HR"}
A_HEAD = f"---\n{HEADS[0]}\n---\n본문"


def person(role: str, dept: str | None, extra=(), status="ACTIVE") -> AuthContext:
    return AuthContext(principal_type="user", user_id=UUID(int=1), status=status, role=role, dept_code=dept, extra_depts=list(extra),
                       active_pack="it_service", snapshot_at="2026-12-26T00:00:00+09:00")


@pytest.fixture
def lgl_reads_all(monkeypatch):
    """법무팀을 전사 열람 대상으로 둔 회사의 묶음. 고르는 설정이 없으므로 배포하는 값 자리를 바꿔 끼움."""
    monkeypatch.setattr(protection, "PROTECTION", Protection(reader_depts=frozenset({"LGL"})))


def test_the_default_bundle_has_no_company_reader():
    assert protection.PROTECTION == Protection() and Protection().reader_depts == frozenset()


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
def test_a_search_condition_exists_only_for_reading_and_deriving(role, gate, lgl_reads_all):
    who, day = person(role, "LGL"), date(2026, 12, 26)
    for make in (lambda: visible_predicate(who, ["base"], gate=gate), lambda: authorization_scope(who, ["base"], day, gate=gate)):
        with pytest.raises(ValueError):
            make()


def test_the_deriving_shield_lets_nobody_in():
    hr = person("EMPLOYEE", "HR")
    assert not derive_shield().lets("A", ["HR"]) and derive_shield().lets("B", ["HR"])
    assert own_shield(hr).lets("A", ["HR"]) and not own_shield(hr).lets("A", ["LGL"])


def test_leaving_the_gate_out_is_an_error_not_reading():
    who, day = person("ADMIN", "HR"), date(2026, 12, 26)
    for call in (lambda: RetrievalQuery("질문"), lambda: visible_predicate(who, ["base"]), lambda: acl_predicate(who, ["base"], day)):
        with pytest.raises(TypeError, match="gate"):
            call()


def test_unknown_grades_are_not_derivable():
    assert [derivable(level) for level in ("A", "B", "C", "D", "Z", None)] == [False, True, True, True, False, False]
    assert [withheld(level) for level in ("A", "B", "Z", None)] == [True, False, False, False]
    assert [denial_reason(*levels) for levels in (("B", "A"), ("A", "C"), ("B", "C"))] == ["grade_a_denied", "grade_a_denied", "dept_forbidden"]


def test_a_company_reader_changes_only_reading_and_only_for_an_admin(lgl_reads_all):
    """기본 묶음의 고정 파일과 견줌: 바뀌는 것은 법무팀 주 소속 ADMIN 의 읽기 SQL(현행 · 그래프 대상)과 지난 판 열람뿐.
    직원은 문서 보기 규칙이 자기 부서까지라 그대로(규칙이 들어오는 2c 에서 열림)."""
    before, now = json.loads(FIXTURE.read_text(encoding="utf-8"))["people"], snapshot()["people"]
    changed = {tuple(old["who"][:4]): old | {} for old, new in zip(before, now, strict=True) if old != new}
    assert set(changed) == {("user", "ACTIVE", "ADMIN", "LGL")}
    old, new = changed.popitem()[1], next(p for p in now if p["who"][:4] == ["user", "ACTIVE", "ADMIN", "LGL"])
    assert {key for key in old if old[key] != new[key]} == {"sql", "header"}  # 검수(review) · 올리기(can_see)는 그대로
    assert [i for i, (a, b) in enumerate(zip(old["sql"], new["sql"], strict=True)) if a != b] == [0, 2]  # 1 · 3 은 ⓐ2, 4 는 사전 · 검수 목록
    assert all("security_level" not in new["sql"][i][0] for i in (0, 2))
    assert all(b >= a for a, b in zip(old["header"], new["header"], strict=True)) and new["header"].count("0") == 6  # 읽을 수 없는 머리말은 계속 닫힘


def test_a_company_reader_does_not_open_the_other_gates(lgl_reads_all):
    admin, manager = person("ADMIN", "LGL"), person("DEPT_MANAGER", "LGL")
    assert read_shield(admin) is None
    assert read_shield(person("ADMIN", "FIN", ["LGL"])) and read_shield(person("ADMIN", "LGL", status="PENDING"))  # 겸직 · 승인 전은 아님
    # ⓐ2: 지난 판 검색 · 용어 · 내보내기
    row = {"head": A_HEAD, "security_level": "A", "is_current": False}
    assert body_start(row, visible_set(admin), read_shield(admin)) is None
    concept = Concept("C", "용어", (), (), "", "it_service", "HR", ("HR",), "A")
    assert usable_concepts(admin, [concept], ["it_service"]) == []
    cited = review.judge({**row, "document_allowed": True}, visible_set(admin), read_shield(admin))
    assert cited.state == "visible" and not export.exportable([("c", None, cited)], ("A", "B", "C", "D"))
    # ⓐ3 · ⓑ · ⓒ
    for who, gate in itertools.product((admin, manager), (Gate.HANDLE, Gate.REVIEW, Gate.RECORD)):
        assert blocks(gate, who, A_HR) is (who is manager or gate is Gate.HANDLE)
    assert _denied_reason(admin, A_HR, {"head": A_HEAD}) == "grade_a_denied"  # 바뀐 글 받기


def test_a_company_reader_still_cannot_change_access_values(lgl_reads_all):
    """ⓓ 열람 값 · 소관 부서 바꾸기는 입구가 ADMIN 만."""
    import asyncio
    for role in ("DEPT_MANAGER", "EMPLOYEE", "NEW_HIRE"):
        with pytest.raises(ApiError) as denied:
            asyncio.run(require_doc_admin(person(role, "LGL")))
        assert (denied.value.http_status, denied.value.code) == (403, "ROLE_REQUIRED")
