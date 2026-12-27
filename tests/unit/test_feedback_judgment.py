"""신고 인용 판정(9경로 계획 B.1): 세 상태 · 등급 · 거부 사유와 그 위에서 만든 목록 인용 · 답변 가림."""
import pytest

from readers import sees
from rag_api.feedback.detail import Loaded
from rag_api.feedback.export import exportable
from rag_api.feedback.review import UNVERIFIED, Judgment, cited_of, citation, golden_evidence, judge
from rag_shared.policy.document_view import EVERY_DEPT, Viewer

ROW = {"chunk_id": "D-1::v1.0::c001", "doc_id": "D-1", "title": "제목", "dept_owner": "FIN"}


def header(level: str | None, depts: str = "[FIN]") -> str:
    line = f"security_level: {level}\n" if level else ""
    return f"---\n{line}allowed_depts: {depts}\n---\nbody"


def row(level="B", allowed=True, current=True, head=None, has_current=True, reference=False):
    return {**ROW, "security_level": level, "document_allowed": allowed, "is_current": current, "head": head, "has_current": has_current,
            "is_reference": reference}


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


@pytest.mark.parametrize("cited, hides, finishes", [
    # 볼 권한이 없어서: 가림도 끝내기 막기도 회사가 고른 등급을 따름. A급은 늘
    (row("A", allowed=False), {(): True, ("B",): True}, {(): False, ("B",): False}),
    (row("B", allowed=False), {(): False, ("B",): True}, {(): True, ("B",): False}),
    # 누구도 확인할 수 없어서만: 가리지만 끝낼 수 있음
    (row("C", current=False, head="no header"), {(): True, ("B",): True}, {(): True, ("B",): True}),
    # 두 까닭이 한 인용에 섞임: 권한이 없는 쪽
    (row("A", allowed=False, current=False, head="no header"), {(): True}, {(): False}),
    (row("B", allowed=False, current=False, head="no header"), {(): True, ("B",): True}, {(): True, ("B",): False}),
    # 급히 내려 현행이 없음: 지금 등급과 인용한 판의 등급에 A 가 없으면 그 까닭으로는 가리지 않음. 못 보는 사람에게는 회사가 고른 등급일 때만(22차 37줄)
    (row("C", has_current=False, head=header("C", "[ALL_EMP]")), {(): False, ("B", "C"): False}, {(): True, ("B", "C"): True}),
    (row("D", current=False, has_current=False, head=header("C", "[ALL_EMP]")), {(): False}, {(): True}),
    (row("C", has_current=False, head=header("B")), {(): False, ("B",): False}, {(): True, ("B",): True}),
    (row("B", has_current=False, head=header("C", "[ALL_EMP]")), {(): False, ("B",): False}, {(): True, ("B",): True}),
    (row("B", current=False, has_current=False, head=header("B", "[HR]")), {(): False, ("B",): False}, {(): True, ("B",): True}),
    (row("B", allowed=False, current=False, has_current=False, head=header("B")), {(): False, ("B",): True, ("C",): False}, {(): True, ("B",): False}),
    (row("B", current=False, has_current=False, head=header("A")), {(): True}, {(): False}),  # 지난 판은 A급이던 B급 문서
    (row("A", has_current=False, head=header("B", "[HR]")), {(): True}, {(): True}),
    (row("B", has_current=False, head=header("Z", "[HR]")), {(): False}, {(): True}),  # 모르는 등급의 판은 문서의 등급으로 봄(계약 1.2)
    (row("B", current=False, has_current=False, head="no header"), {(): True}, {(): True}),
    (row("C", current=False, has_current=False, head=header("A")), {(): True}, {(): False}),
    (row("A", allowed=False, has_current=False, head=header("A")), {(): True}, {(): False}),
    (row("C", has_current=False, head="no header"), {(): True}, {(): True}),
    # 외부 참고 사례: 볼 수 있는 사람에게는 등급과 상관없이, 못 보는 사람에게는 A급이나 회사가 고른 등급만 가림(22차 37줄)
    (row("C", has_current=False, reference=True, head=header("C", "[ALL_EMP]")), {("B", "C"): False}, {("B", "C"): True}),
    (row("B", has_current=False, reference=True, head=header("B", "[HR]")), {("B", "C"): False}, {("B", "C"): True}),
    (row("B", allowed=False, has_current=False, reference=True, head=header("B")), {(): False, ("B",): True}, {(): True, ("B",): False}),
    (row("A", allowed=False, has_current=False, reference=True, head=header("A")), {(): True}, {(): False}),
    (row("B", has_current=False, reference=True, head="no header"), {(): True}, {(): True}),
    # C급을 못 보게 좁힌 회사: 내려간 C급도 그 사람에게는 가림
    (row("C", allowed=False, has_current=False, head=header("C", "[ALL_EMP]")), {(): False, ("C",): True}, {(): True, ("C",): False}),
])
def test_why_the_answer_is_hidden_decides_who_finishes(cited, hides, finishes):
    judgment = judge(cited, sees(("PUBLIC", "ALL_EMP", "HR"), ("HR",)))
    assert {levels: judgment.hides_answer(levels) for levels in hides} == hides
    assert {levels: Loaded({}, [("c", cited, judgment)], {}).can_finish(levels) for levels in finishes} == finishes
    if not cited["has_current"]:  # 근거로는 여전히 확인하지 못한 것: 후보로 표시하지도 내보내지도 못함
        assert (judgment.state, judgment.levels) == ("unverified", ())
        assert not exportable([("c", cited, judgment)], ("A", "B", "C", "D")) and golden_evidence([(None, cited, judgment)]) == [(None, None, UNVERIFIED)]


def test_one_citation_without_the_right_is_enough():
    seen, gone, closed = Judgment("visible", ("C", "C")), UNVERIFIED, Judgment("denied", ("A", "A"), "grade_a_denied")
    assert Loaded({}, [("a", ROW, seen), ("b", None, gone)], {}).can_finish(()) and Loaded({}, [], {}).can_finish(())
    assert not Loaded({}, [("a", ROW, seen), ("b", None, gone), ("c", ROW, closed)], {}).can_finish(())


def test_an_unreadable_past_version_is_open_to_whoever_sees_every_document():
    """답변도 근거도 보이지만 등급을 모르므로 Golden QA 의 근거로는 여전히 확인하지 못한 것."""
    judgment = judge(row("C", current=False, head="no header"), Viewer((EVERY_DEPT,), None))
    assert judgment == Judgment("visible") and not judgment.hides_answer(("C",)) and Loaded({}, [("c", ROW, judgment)], {}).can_finish(("C",))
    assert not exportable([("c", ROW, judgment)], ("B", "C", "D")) and golden_evidence([(None, ROW, judgment)]) == [(None, None, UNVERIFIED)]


V1, V2, V3 = "v1", "v2", "v3"  # 판 번호
C, B = Judgment("visible", ("C", "C")), Judgment("visible", ("B", "B"))
FIRST, SECOND = {**ROW, "doc_version": "v1.0"}, {"doc_id": "D-2", "doc_version": "v1.0", "title": "둘째", "dept_owner": "HR"}
ONE, TWO = "D-1::v1.0::c001", "D-2::v1.0::c001"


def cites(chunk_ids, versions) -> list:
    stored = {"created_at": 1, "feedback_id": 2, "cited_chunk_ids": chunk_ids, "cited_version_ids": versions}
    return cited_of(stored, {(1, 2): {V1: (FIRST, C), V2: (SECOND, B)}})


def test_a_source_left_out_of_the_report_is_judged_by_its_version():
    """번호 없이 판만 적힌 근거(답변에 보였는데 신고에서 빠진 것)도 같은 판정. 판도 모르거나(잇기 실패) 계보를 확인 못 하면 확인하지 못한 인용."""
    assert cites([ONE, None], [V1, V2]) == [(ONE, FIRST, C), (None, SECOND, B)]
    assert cites([None], [V2]) == [(None, SECOND, B)]
    assert cites([ONE, None], [V1, None]) == cites([ONE, None], [V1, V3]) == [(ONE, FIRST, C), (None, None, UNVERIFIED)]
    assert cites([ONE, None, None], [V1, None, V2])[1:] == [(None, None, UNVERIFIED), (None, SECOND, B)]  # 못 읽어 지운 번호와 빠진 근거


@pytest.mark.parametrize("chunk_ids, versions", [
    ([ONE, None], [V1]), ([None, ONE], [V1]), ([None], []), ([ONE, None], [V1, V2, V2]),  # 길이가 다름
    ([None, ONE], [V1, V2]), ([ONE, None], [V2, V1]), ([ONE, TWO, None], [V2, V1, V2]),    # 순서가 다름: 번호 있는 칸의 판이 나란하지 않음
    ([ONE, None], [V1, V1]), ([None, None], [V2, V2]),                                      # 다른 칸의 판이 겹쳐 적힘
])
def test_moved_rows_whose_arrays_do_not_line_up_close_the_answer(chunk_ids, versions):
    """옮겨 온 행의 두 배열은 순서와 길이가 따로임. 번호 없는 칸에 엉뚱한 판(볼 수 있는 문서)이 짝지어져 답변이 열리지 않음. 번호 있는 인용은 자리와 상관없이 제 판으로 봄."""
    cited = cites(chunk_ids, versions)
    assert [c for c in cited if c[0] is None] == [(None, None, UNVERIFIED)] * chunk_ids.count(None)
    assert any(judgment.hides_answer(()) for *_, judgment in cited)
    assert [row for chunk_id, row, _ in cited if chunk_id is not None] == [
        {ONE: (V1, FIRST), TWO: (V2, SECOND)}[c][1] if {ONE: V1, TWO: V2}[c] in versions else None for c in chunk_ids if c]


@pytest.mark.parametrize("left_out, seen", [
    (Judgment("visible", ("C", "D")), []), (Judgment("denied", ("C", "C"), "dept_forbidden"), []),
    (Judgment("visible", ("B", "B")), [UNVERIFIED]), (Judgment("denied", ("C", "B"), "dept_forbidden"), [UNVERIFIED]), (Judgment("visible", ("A", "A")), [UNVERIFIED]),
    (Judgment("denied", reason="header_unreadable"), [UNVERIFIED]), (UNVERIFIED, [UNVERIFIED]),
])
def test_golden_evidence_holds_back_a_report_that_left_out_a_department_source(left_out, seen):
    """빠진 근거가 부서 문서면 볼 수 있는 사람에게도 근거를 확인할 수 없는 신고(22차 65줄). 전 직원이 읽는 문서면 세지 않음. 번호 있는 인용은 그대로."""
    cited = [(ONE, FIRST, B)]
    assert golden_evidence([*cited, (None, SECOND, left_out)]) == cited + [(None, None, judgment) for judgment in seen]
    assert golden_evidence([(None, SECOND, left_out)]) == [(None, None, judgment) for judgment in seen]
