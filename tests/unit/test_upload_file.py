"""접수가 형식을 가리는 자리: 확장자는 읽기 전에, 내용은 읽은 뒤에. 올린 파일은 바이트 그대로 보관하고 머리말은 화면 입력으로 씀."""
import unicodedata

import pytest
from convert_files import docx, hwpx, lines, packed, pdf
from fakes import settings_snapshot
from intake_fakes import MemoryIntake
from test_ingestion import DEPTS, DOC, FORM, act_as, issues, make_app, upload, who

from rag_pipeline.convert.errors import FAILURES
from rag_pipeline.convert.guides import GUIDES
from rag_pipeline.ingestion import DocInfo
from rag_pipeline.original import unpack
from rag_shared.policy_settings import DEFAULTS
from rag_shared.policy_settings.upload_review_permissions import UploadReviewPermissions
from rag_shared.version_header import parse_source

TEXT = "제1조(목적) 이 규정은 정산을 정한다."
FILES = {"docx": docx(TEXT), "hwpx": hwpx(TEXT), "pdf": pdf(lines(TEXT))}


@pytest.fixture
def app():
    app = make_app()
    act_as(app, who())
    return app


def formats(app, **values):
    app.state.settings_snapshot = settings_snapshot(departments=DEPTS, upload_formats=DEFAULTS["upload_formats"].model_copy(update=values))


@pytest.mark.parametrize("name", FILES)
@pytest.mark.parametrize("filename", ["여비규정.{}", "여비규정 v1.2.최종.{}", "NFD"])
def test_a_document_is_stored_whole_behind_a_header_from_the_form(app, name, filename):
    filename = unicodedata.normalize("NFD", "여비규정.") + name.upper() if filename == "NFD" else filename.format(name)
    stored = []
    res = upload(app, FILES[name], name=filename, stored=stored, **FORM)
    assert res.status_code == 202, res.text
    assert res.json()["warnings"] == []
    original = unpack(stored[0]["data"])
    assert (original.source_format, original.file) == (name, FILES[name])
    meta, body = parse_source(original.text)
    assert (meta["doc_id"], meta["title"], meta["allowed_depts"], body) == ("IT-FIN-009", "외주 대금 정산", ["FIN", "HR"], "")
    assert stored[0]["key"] == "IT-FIN-009.md" and stored[0]["reservation"].media_type == "application/octet-stream"
    job = app.state.intake.jobs[res.json()["job_id"]]
    assert (job.source_format, job.requires_review) == (name, True)  # 관리자가 올려도 검수로
    assert app.state.intake.reservations[job.job_id].source_format == name
    assert job.view()["source_format"] == name
    assert "여비규정" not in unicodedata.normalize("NFC", repr(stored[0]["reservation"]) + original.text)  # 파일 이름은 남기지 않음


def test_markdown_is_stored_and_answered_as_before(app):
    stored = []
    text = DOC.replace("IT-FIN-008", "IT-FIN-010").replace("\n", "\r\n")
    assert upload(app, "\ufeff" + text, stored=stored).status_code == 202
    assert stored[0]["data"] == ("\ufeff" + text).encode() and stored[0]["reservation"].media_type == "text/markdown; charset=utf-8"
    job = next(iter(app.state.intake.jobs.values()))
    assert (job.source_format, job.requires_review) == ("md", True)


@pytest.mark.parametrize("filename, data, issue, says", [
    ("규정.hwp", b"x", "DATA:INVALID_VALUE:file", "HWPX(.hwpx)로 저장해"), ("규정.doc", b"x", "DATA:INVALID_VALUE:file", "DOCX(.docx)로 저장해"),
    ("규정.pptx", b"x", "DATA:INVALID_VALUE:file", "PDF(.pdf) 파일 하나를 올립니다."), ("규정", b"x", "DATA:INVALID_VALUE:file", "Word(.docx)"),
    ("규정.pdf", FILES["docx"], "DATA:CONVERT_FORMAT_MISMATCH", "확장자와 다릅니다"), ("규정.docx", FILES["hwpx"], "DATA:CONVERT_FORMAT_MISMATCH", "확장자와 다릅니다"),
    ("규정.docx", packed({"xl/workbook.xml": "<a/>"}), "DATA:CONVERT_FORMAT_MISMATCH", "확장자와 다릅니다"),
    ("규정.docx", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + "EncryptedPackage".encode("utf-16-le"), "DATA:CONVERT_ENCRYPTED", "암호"),
    ("규정.pdf", b"\x9b DRMONE  This Document is encrypted", "DATA:CONVERT_ENCRYPTED", "DRM"), ("규정.docx", b"PK\x03\x04", "DATA:CONVERT_BROKEN", "깨져"),
    ("규정.pdf", b"", "DATA:CONVERT_FORMAT_MISMATCH", "확장자와 다릅니다")])
def test_a_file_that_cannot_be_taken_is_refused_with_what_to_do(app, filename, data, issue, says):
    res = upload(app, data, name=filename, **FORM)
    assert (res.status_code, issues(res)) == (422, [issue]) and says in res.json()["error"]["message"]
    assert "규정." not in res.text and app.state.intake.denied == []  # 형식 오류는 감사에 남기지 않음(16차 2절 #1)


def test_the_company_decides_which_formats_come_in_and_which_are_published_at_once(app):
    direct = {"who": {"roles": ["ADMIN"]}, "scope": "all", "formats": ["pdf"], "actions": ["upload_new", "publish_new"]}
    rules = DEFAULTS["upload_review_permissions"].model_dump(mode="json")
    app.state.settings_snapshot = settings_snapshot(
        departments=DEPTS, upload_formats=DEFAULTS["upload_formats"].model_copy(update={"allowed": ("md", "pdf")}),
        upload_review_permissions=UploadReviewPermissions.model_validate(rules | {"rules": [*rules["rules"], direct]}))
    res = upload(app, FILES["docx"], name="a.docx", **FORM)
    assert issues(res) == ["DATA:INVALID_VALUE:file"] and res.json()["error"]["message"] == "Markdown(.md) · PDF(.pdf) 파일 하나를 올립니다."
    old = upload(app, b"x", name="a.doc", **FORM)  # 받지 않는 형식으로 저장하라고 하지 않음
    assert old.json()["error"]["message"] == "Markdown(.md) · PDF(.pdf) 파일 하나를 올립니다."
    assert upload(app, FILES["pdf"], name="a.pdf", stored=[], **FORM).status_code == 202
    assert next(iter(app.state.intake.jobs.values())).requires_review is False


def test_an_admin_is_stopped_at_the_door_when_a_version_waits_for_review(app):
    """바로 게시하는 전사 관리자는 지나감(경계 계약 4.3)."""
    async def lookup(doc_id):
        return DocInfo("FIN", ("FIN", "HR"), "B", has_pending_review=True)
    app.state.lookup_doc = lookup
    form = FORM | {"doc_id": "IT-FIN-008"}
    for actor, status in ((who(), 409), (who("CEO", "COMMON"), 202)):
        act_as(app, actor)
        for data, name in ((FILES["pdf"], "a.pdf"), ("본문\n", "a.md")):
            assert upload(app, data, name=name, mode="new_version", stored=[], **form).status_code == status
            app.state.intake = MemoryIntake({"IT-FIN-008": None})


@pytest.mark.parametrize("value", ['"pdf"', "md", ""])
def test_an_uploaded_header_cannot_name_the_format(app, value):
    res = upload(app, DOC.replace("IT-FIN-008", "IT-FIN-010").replace("source_tier: 1\n", f"source_tier: 1\nsource_format: {value}\n"))
    assert (res.status_code, issues(res)) == (422, ["DATA:INVALID_VALUE:source_format"])


def test_every_failure_has_a_guide():
    assert set(GUIDES) == FAILURES
    for name in ("TEXT_LOST", "FAILED"):
        assert "담당자에게 알려" in GUIDES[f"DATA:CONVERT_{name}"]
    assert "옆으로 돌아간" in GUIDES["DATA:CONVERT_EMPTY"]
