"""머리말이 있는 개정판에서 열람 값(등급 · 허용 부서)을 적지 않으면 문서의 지금 값을 이음(16차 회신 4절 #8)."""
import pytest
from test_ingestion import DOC, act_as, issues, make_app, upload, who

from rag_pipeline.ingestion import DocInfo
from rag_shared.version_header import parse_source

UNSAID = DOC.replace("allowed_depts: [FIN]\n", "")
REVISION = {"mode": "new_version", "doc_id": "IT-FIN-008"}


@pytest.fixture
def app():
    app = make_app()
    act_as(app, who())
    return app


def looked_up(app, info) -> list[str]:
    calls = []

    async def lookup(asked):
        calls.append(asked)
        return info if asked == "IT-FIN-008" else None
    app.state.lookup_doc = lookup
    return calls


@pytest.mark.parametrize("text", [UNSAID, DOC.replace("[FIN]", ""), DOC.replace("[FIN]", '""')])
def test_unsaid_departments_follow_the_document_and_are_stored(app, text):
    calls = looked_up(app, DocInfo("FIN", ("HR", "FIN"), "B"))
    stored = []
    res = upload(app, text, stored=stored, **REVISION, effective_to="2027-12-31")
    assert res.status_code == 202, res.text
    meta, body = parse_source(stored[0]["data"].decode())
    assert (meta["allowed_depts"], meta["effective_to"], meta["title"]) == (["HR", "FIN"], "2027-12-31", "지출결의서 작성 매뉴얼")
    assert body == parse_source(DOC)[1]
    (reservation,) = app.state.intake.reservations.values()
    assert reservation.accepted_scope == {"security_level": "B", "allowed_depts": ["HR", "FIN"]}
    assert calls == ["IT-FIN-008"]


@pytest.mark.parametrize("blank", ["allowed_depts:\neffective_to:\n", "allowed_depts: ''\neffective_to: \"\"  # 없음\n", "  allowed_depts :\n\n effective_to:\n"])
def test_a_blank_cell_is_replaced_not_repeated(app, blank):
    looked_up(app, DocInfo("FIN", ("FIN",), "B"))
    stored = []
    res = upload(app, UNSAID.replace("dept_owner", blank + "dept_owner"), stored=stored, **REVISION, effective_to="2027-12-31")
    assert res.status_code == 202, res.text
    lines = stored[0]["data"].decode().split("---\n")[1].splitlines()
    assert [line for line in lines if "allowed_depts" in line or "effective_to" in line] == ['effective_to: "2027-12-31"', "allowed_depts: [FIN]"]
    assert parse_source(stored[0]["data"].decode())[0]["dept_owner"] == "FIN"


@pytest.mark.parametrize("written", [
    "allowed_depts: [HR]\nallowed_depts:\n",
    "allowed_depts:\nallowed_depts:\n"])
def test_departments_we_cannot_read_are_not_guessed(app, written):
    """칸이 정말 비었을 때만 문서 값을 잇고, 읽지 못한 꼴은 돌려보냄."""
    looked_up(app, DocInfo("FIN", ("FIN",), "B"))
    assert issues(upload(app, UNSAID.replace("dept_owner", written + "dept_owner"), **REVISION)) == ["DATA:MISSING_FIELD:allowed_depts"]


@pytest.mark.parametrize("written", [
    "allowed_depts:\n  - HR\n", " allowed_depts :\n\n- HR\n", "allowed_depts:\n  # 인사만\n  - HR\n", "allowed_depts:\n# 인사만\n- HR\n"])
def test_departments_listed_one_per_line_are_what_the_file_says(app, written):
    act_as(app, who(extra=("HR",)))
    text = UNSAID.replace("dept_owner", written + "dept_owner")
    looked_up(app, DocInfo("FIN", ("FIN",), "B"))
    assert issues(upload(app, text, **REVISION)) == ["DATA:ACL_CHANGED"]
    looked_up(app, DocInfo("FIN", ("HR",), "B"))
    stored = []
    assert upload(app, text, stored=stored, **REVISION, effective_to="2027-12-31").status_code == 202
    meta, _ = parse_source(stored[0]["data"].decode())
    assert (meta["allowed_depts"], meta["effective_to"]) == (["HR"], "2027-12-31")


@pytest.mark.parametrize("written", ["  - FIN: 재무", "  [HR]", "  HR", "  HR: true"])
def test_departments_that_are_not_one_text_each_are_refused(app, written):
    looked_up(app, DocInfo("FIN", ("FIN",), "B"))
    assert issues(upload(app, UNSAID.replace("dept_owner", f"allowed_depts:\n{written}\ndept_owner"), **REVISION)) == ["DATA:ALLOWED_DEPTS"]


def test_a_blank_cell_at_the_end_of_the_header_is_blank(app):
    looked_up(app, DocInfo("FIN", ("FIN",), "B"))
    assert upload(app, UNSAID.replace("\n---\n#", "\nallowed_depts:\n---\n#"), stored=[], **REVISION).status_code == 202


def test_said_departments_that_differ_are_still_refused(app):
    looked_up(app, DocInfo("FIN", ("HR", "FIN"), "B"))
    assert issues(upload(app, DOC, **REVISION)) == ["DATA:ACL_CHANGED"]
    assert issues(upload(app, UNSAID.replace("dept_owner", "security_level: C\ndept_owner"), **REVISION)) == ["DATA:INVALID_VALUE:security_level"]


def test_an_empty_list_is_said_so_nothing_is_guessed(app):
    looked_up(app, DocInfo("FIN", ("FIN",), "B"))
    assert issues(upload(app, DOC.replace("[FIN]", "[]"), **REVISION)) == ["DATA:MISSING_FIELD:allowed_depts"]


def test_a_new_document_still_needs_departments(app):
    assert issues(upload(app, UNSAID)) == ["DATA:MISSING_FIELD:allowed_depts"]


@pytest.mark.parametrize("role, dept, level", [("DEPT_MANAGER", "HR", "B"), ("EMPLOYEE", "LGL", "A"), ("ADMIN", "LGL", "A")])
def test_a_hidden_document_answers_like_a_missing_one(app, role, dept, level):
    act_as(app, who(role, "FIN"))
    seen = []
    for info in (DocInfo(dept, (dept,), level), None):
        calls = looked_up(app, info)
        res = upload(app, UNSAID, **REVISION)
        body = res.json()
        body["error"].pop("trace_id")
        seen.append((res.status_code, body, calls))
    assert seen[0] == seen[1] and seen[0][0] == 422 and app.state.intake.denied == []
    assert seen[0][1]["error"]["issues"] == ["DATA:MISSING_FIELD:allowed_depts"]


def test_another_document_in_the_header_is_refused(app):
    looked_up(app, DocInfo("FIN", ("FIN",), "B"))
    assert issues(upload(app, UNSAID.replace("IT-FIN-008", "IT-FIN-009"), **REVISION)) == ["DATA:INVALID_VALUE:doc_id"]
