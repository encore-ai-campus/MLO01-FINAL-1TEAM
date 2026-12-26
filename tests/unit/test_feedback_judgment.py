"""신고 인용 판정(9경로 계획 B.1): 세 상태 · 등급 · 거부 사유와 그 위에서 만든 목록 인용 · 답변 가림."""
import pytest

from readers import sees
from rag_api.feedback.review import UNVERIFIED, Judgment, cited_of, citation, judge

ROW = {"chunk_id": "D-1::v1.0::c001", "doc_id": "D-1", "title": "제목", "dept_owner": "FIN"}


def header(level: str | None, depts: str = "[FIN]") -> str:
    line = f"security_level: {level}\n" if level else ""
    return f"---\n{line}allowed_depts: {depts}\n---\nbody"


def row(level="B", allowed=True, current=True, head=None):
    return {**ROW, "security_level": level, "document_allowed": allowed, "is_current": current, "head": head}


@pytest.mark.parametrize("cited, depts, own, expected", [
    (row("C"), ["ALL_EMP"], ["HR"], Judgment("visible", ("C", "C"))),
    (row("A", allowed=False), None, ["HR"], Judgment("denied", ("A", "A"), "grade_a_denied")),
    (row("B", allowed=False), ["HR"], ["HR"], Judgment("denied", ("B", "B"), "dept_forbidden")),
    # 지난 판은 머리말 등급 · 허용 부서로 판정, 머리말에 등급이 없으면 현행 문서 등급
    (row("B", current=False, head=header("A")), None, ["HR"], Judgment("denied", ("B", "A"), "grade_a_denied")),
    (row("C", current=False, head=header("B")), ["HR"], ["HR"], Judgment("denied", ("C", "B"), "dept_forbidden")),
    (row("C", current=False, head=header(None, "[ALL_EMP]")), ["ALL_EMP"], [], Judgment("visible", ("C", "C"))),
    # 문서가 막히면 판이 열려도 못 봄
    (row("B", allowed=False, current=False, head=header("C", "[ALL_EMP]")), ["ALL_EMP"], [],
     Judgment("denied", ("B", "C"), "dept_forbidden")),
    # 머리말 손상: 없음 · YAML 오류 · 허용 부서가 목록이 아님 · 빈 목록
    (row("C", current=False, head="no header"), None, ["HR"], Judgment("denied", reason="header_unreadable")),
    (row("C", current=False, head="---\n[: x\n---\nbody"), None, ["HR"], Judgment("denied", reason="header_unreadable")),
    (row("C", current=False, head=header("C", "{a: b}")), None, ["HR"], Judgment("denied", reason="header_unreadable")),
    (row("C", current=False, head=header("C", "[]")), None, ["HR"], Judgment("denied", reason="header_unreadable")),
])
def test_judge_states(cited, depts, own, expected):
    assert judge(cited, sees(depts and tuple(depts), tuple(own))) == expected


@pytest.mark.parametrize("judgment, hides, dept", [
    (Judgment("visible", ("C", "D")), False, False),
    (Judgment("denied", ("B", "B"), "dept_forbidden"), False, True),
    (Judgment("denied", ("C", "C"), "dept_forbidden"), False, False),  # 벤치마크 등 C · D 거부는 부서도 안 보임
    (Judgment("denied", ("B", "A"), "grade_a_denied"), True, False),
    (Judgment("denied", reason="header_unreadable"), True, False),
    (UNVERIFIED, True, False),
])
def test_answer_and_department_masking(judgment, hides, dept):
    assert judgment.hides_answer(()) is hides and judgment.shows_dept is dept
    shown = citation(ROW["chunk_id"], ROW, judgment).model_dump()
    if judgment.state == "visible":
        assert shown == ROW
    else:
        assert shown == {"chunk_id": ROW["chunk_id"], "doc_id": None, "title": None, "dept_owner": "FIN" if dept else None}


@pytest.mark.parametrize("judgment, by_levels", [
    # 문서의 지금 등급이나 인용한 판의 등급 가운데 하나라도 고른 등급이면 가림. 볼 수 있는 인용은 등급과 상관없이 안 가림
    (Judgment("visible", ("B", "B")), {(): False, ("B",): False, ("B", "C"): False}),
    (Judgment("denied", ("B", "B"), "dept_forbidden"), {(): False, ("B",): True, ("C",): False}),
    (Judgment("denied", ("C", "B"), "dept_forbidden"), {(): False, ("B",): True, ("C",): True}),
    (Judgment("denied", ("B", "C"), "dept_forbidden"), {(): False, ("B",): True, ("C",): True}),
    (Judgment("denied", ("C", "C"), "dept_forbidden"), {("B",): False, ("C",): True}),
    # 핵심 보호: 목록과 상관없이 늘
    (Judgment("denied", ("B", "A"), "grade_a_denied"), {(): True, ("C",): True}),
    (Judgment("denied", reason="header_unreadable"), {(): True, ("C",): True}),
    (UNVERIFIED, {(): True, ("C",): True}),
])
def test_the_company_picks_which_unseen_grades_hide_the_answer(judgment, by_levels):
    assert {levels: judgment.hides_answer(levels) for levels in by_levels} == by_levels


def test_null_citation_element_stays_unverified():
    """배열의 NULL 원소는 버리지 않고 확인하지 못한 인용(답변 가림 · 후보 거절 · 내보내기 제외가 봄)."""
    stored = {"created_at": 1, "feedback_id": 2, "cited_chunk_ids": [ROW["chunk_id"], None]}
    visible = Judgment("visible", ("C", "C"))
    assert cited_of(stored, {(1, 2, ROW["chunk_id"]): (ROW, visible)}) == [(ROW["chunk_id"], ROW, visible), (None, None, UNVERIFIED)]
