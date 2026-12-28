"""사규 빌더의 발행 표시(builder.md 5.2 · 6.2): 업로드 입력 넷, 근거 문서의 재판정, 감사. DB · 저장소 없이."""
import asyncio

import pytest
from test_ingestion import FORM, act_as, issues, make_app, upload, who

from rag_pipeline import ingestion
from rag_pipeline.builder_upload import replaces_notices
from rag_pipeline.document_lookup import DocInfo
from rag_shared.errors import ApiError
from rag_shared.policy.document_view import Group, Viewer
from rag_shared.version_header import parse_source

BODY = "# 외주 대금 정산\n\n## 제1조 (목적)\n본문.\n"
FORM = {k: v for k, v in FORM.items() if k != "doc_id"} | {"allowed_depts": "FIN"}
PUBLISH = {"via": "builder", "figures_confirmed": "true", "source_doc_ids": ""}
DOCS = {
    "IT-FIN-101": DocInfo("FIN", ("FIN",), "B"), "IT-FIN-102": DocInfo("FIN", ("FIN", "HR"), "B"), "IT-HR-103": DocInfo("HR", ("ALL_EMP",), "C"),
    "IT-HR-104": DocInfo("HR", ("HR",), "B"), "IT-HR-105": DocInfo("HR", ("HR",), "A"), "IT-FIN-106": DocInfo("FIN", ("FIN",), "A"),
    "IT-FIN-107": DocInfo("FIN", ("FIN",), "B", is_published=False),  # 승인 전 초안
    "STD-HR-201": DocInfo("HR", ("PUBLIC",), "D", "standard_template"), "STD-HR-202": DocInfo("HR", ("PUBLIC",), "D", "standard_template", replaced_by="IT-FIN-101"),
    "STD-HR-203": DocInfo("HR", ("PUBLIC",), "D", "standard_template", replaced_by="IT-HR-104"),
}


@pytest.fixture
def app():
    app = make_app()
    app.state.asked = []

    async def lookup(doc_id):
        app.state.asked.append(doc_id)
        return DOCS.get(doc_id)
    app.state.lookup_doc = lookup
    app.state.audited = []
    record = app.state.intake.record_intake

    async def recorded(job, *, source_type, detail, ip):
        app.state.audited.append((source_type, detail))
        await record(job, source_type=source_type, detail=detail, ip=ip)
    app.state.intake.record_intake = recorded
    act_as(app, who("DEPT_MANAGER"))
    return app


def publish(app, **changes):
    stored: list = []
    form = {k: v for k, v in {**FORM, **PUBLISH, **changes}.items() if v is not None}
    return upload(app, BODY, stored=stored, **form), stored


def test_a_publication_says_so_and_names_its_sources(app):
    res, stored = publish(app, source_doc_ids="IT-FIN-101, STD-HR-201,IT-FIN-101", replaces_doc_id="STD-HR-201", reason="연차 규정 제정")
    assert res.status_code == 202, res.text
    (source_type, detail), = app.state.audited
    assert source_type == "builder"
    assert {k: detail[k] for k in ("via", "source_origin", "source_doc_ids", "replaces_doc_id", "figures_confirmed", "doc_id", "reason")} == {
        "via": "builder", "source_origin": "builder", "source_doc_ids": ["IT-FIN-101", "STD-HR-201"], "replaces_doc_id": "STD-HR-201",
        "figures_confirmed": True, "doc_id": res.json()["doc_id"], "reason": "연차 규정 제정"}
    assert {"intake_id", "trace_id"} <= detail.keys()
    meta, body = parse_source(stored[0]["data"].decode())
    assert meta["replaces_doc_id"] == "STD-HR-201" and meta["doc_type"] == "official_policy" and body == BODY.strip()


def test_only_laws_as_sources_is_an_empty_value(app):
    res, stored = publish(app)
    assert res.status_code == 202 and app.state.audited[0][1]["source_doc_ids"] == [] and b"replaces_doc_id" not in stored[0]["data"]


@pytest.mark.parametrize("changes, code", [
    ({"via": "batch_import"}, "DATA:INVALID_VALUE:via"), ({"via": ""}, "DATA:INVALID_VALUE:via"),
    ({"figures_confirmed": None}, "DATA:INVALID_VALUE:figures_confirmed"), ({"figures_confirmed": "false"}, "DATA:INVALID_VALUE:figures_confirmed"),
    ({"source_doc_ids": None}, "DATA:MISSING_FIELD:source_doc_ids"),
    ({"source_doc_ids": ",".join(f"IT-FIN-{n}" for n in range(300, 311))}, "DATA:INVALID_VALUE:source_doc_ids"),
    ({"source_doc_ids": "../IT-FIN-101"}, "DATA:INVALID_VALUE:source_doc_ids"), ({"source_doc_ids": "담당 010-1234-5678"}, "DATA:INVALID_VALUE:source_doc_ids"),
    ({"replaces_doc_id": "std-1"}, "DATA:INVALID_VALUE:replaces_doc_id"),
    ({"replaces_doc_id": "IT-FIN-101"}, "DATA:INVALID_VALUE:replaces_doc_id"),  # 표준 양식이 아님
    ({"replaces_doc_id": "STD-HR-201", "security_level": "A"}, "DATA:INVALID_VALUE:replaces_doc_id"),
    *(({"replaces_doc_id": "STD-HR-201", "doc_type": kind}, "DATA:INVALID_VALUE:replaces_doc_id") for kind in ("standard_template", "ojt_guide")),  # 사규만 대신함
    *(({"via": via, "figures_confirmed": None, "source_doc_ids": None, name: value}, f"DATA:INVALID_VALUE:{name}") for via in (None, "upload")
      for name, value in (("figures_confirmed", "true"), ("source_doc_ids", ""), ("replaces_doc_id", "STD-HR-201"))),
])
def test_a_wrong_publication_is_refused(app, changes, code):
    res, stored = publish(app, **changes)
    assert res.status_code == 422 and code in issues(res) and not stored and not app.state.intake.denied


def test_the_header_of_a_file_cannot_name_what_it_replaces(app):
    stored: list = []
    text = f"---\n{''.join(f'{k}: {v}{chr(10)}' for k, v in FORM.items() if k != 'allowed_depts')}allowed_depts: [FIN]\ndoc_id: IT-FIN-300\nreplaces_doc_id: STD-HR-201\n---\n{BODY}"
    for form in ({}, PUBLISH):
        res = upload(app, text, stored=stored, **form)
        assert res.status_code == 422 and issues(res) == ["DATA:INVALID_VALUE:replaces_doc_id"] and not stored


def test_a_source_that_is_not_there_and_one_that_is_hidden_get_the_same_answer(app):
    """응답도, 찾아보는 수도, 남기는 줄의 수도 같음(16차 92줄). 승인 전 초안은 볼 수 있는 부서에서도 없는 것(서비스 기획서 v2.0 42줄)."""
    seen = {}
    for name in ("IT-FIN-999", "IT-HR-104", "IT-HR-105", "IT-FIN-107"):
        for key in ("source_doc_ids", "replaces_doc_id"):
            app.state.asked.clear()
            app.state.intake.denied.clear()
            res, stored = publish(app, **{key: name})
            body = res.json()
            body["error"].pop("trace_id", None)
            body.pop("trace_id", None)
            detail, = app.state.intake.denied
            seen.setdefault(str((res.status_code, body, len(app.state.asked), sorted(detail))), []).append(name)
            assert not stored and detail["via"] == "builder_sources" and detail["doc_id"] == name
            assert detail["reason"] == {"IT-HR-104": "dept_forbidden", "IT-HR-105": "grade_a_denied"}.get(name, "not_found")
    assert len(seen) == 1 and next(iter(seen)).startswith("(404")


def test_every_hidden_source_leaves_a_line(app):
    res, _ = publish(app, source_doc_ids="IT-HR-104,IT-FIN-101,IT-FIN-999")
    assert res.status_code == 404 and [d["doc_id"] for d in app.state.intake.denied] == ["IT-HR-104", "IT-FIN-999"]


@pytest.mark.parametrize("scope, sources, wider", [
    ({"allowed_depts": "FIN"}, "IT-FIN-101,IT-HR-103,IT-FIN-102", []), ({"allowed_depts": "FIN,HR"}, "IT-FIN-101,IT-FIN-102", ["IT-FIN-101"]),
    ({"allowed_depts": "ALL_EMP"}, "IT-FIN-101,IT-HR-103,IT-FIN-102", ["IT-FIN-101", "IT-FIN-102"]),
    ({"allowed_depts": "FIN"}, "IT-FIN-106", ["IT-FIN-106"]), ({"allowed_depts": "FIN", "security_level": "A"}, "IT-FIN-106,IT-FIN-101", []),
])
def test_a_rule_is_not_open_to_people_who_may_not_see_its_sources(app, scope, sources, wider):
    act_as(app, who("COMPANY_ADMIN"))
    res, stored = publish(app, source_doc_ids=sources, **scope)
    assert (res.status_code, [] if res.status_code == 202 else issues(res)) == (422 if wider else 202, [f"SCOPE_WIDER_THAN_SOURCE:{name}" for name in wider])
    assert bool(stored) is not bool(wider)


def test_a_template_somebody_else_replaced(app):
    """대신한 사규를 볼 수 있으면 409. 볼 수 없으면 있다는 것이 드러나지 않게 여느 양식처럼 받음."""
    assert publish(app, replaces_doc_id="STD-HR-202")[0].status_code == 409
    assert publish(app, replaces_doc_id="STD-HR-203")[0].status_code == 202


def test_the_call_limit_comes_before_the_sources(app, monkeypatch):
    """막은 근거마다 감사가 남으므로, 한도에 걸린 요청은 근거를 보지 않고 한 줄도 남기지 않음."""
    async def full(*args):
        raise ApiError(503, "SERVICE_UNAVAILABLE", "한도를 확인하지 못했습니다.")
    monkeypatch.setattr(ingestion, "enforce", full)
    app.state.asked.clear()
    assert publish(app, source_doc_ids="IT-HR-104,IT-FIN-999")[0].status_code == 503
    assert not app.state.intake.denied and not {"IT-HR-104", "IT-FIN-999"} & set(app.state.asked)


@pytest.mark.parametrize("template, told", [("STD-HR-202", True), ("STD-HR-203", False), ("STD-HR-201", False), ("STD-HR-999", False)])
def test_a_link_that_was_not_made_is_told_only_to_people_who_may_see_the_other_rule(app, template, told):
    async def lookup(doc_id):
        return DOCS.get(doc_id)
    view = Viewer((Group(("PUBLIC", "ALL_EMP", "FIN"), None),), ())
    got = asyncio.run(replaces_notices("IT-FIN-300", template, view, lookup))
    assert got == (("WARN:REPLACES_TAKEN",) if told else ()) and asyncio.run(replaces_notices("IT-FIN-101", template, view, lookup)) == ()


def test_the_permission_to_upload_comes_first(app):
    act_as(app, who("NEW_HIRE"))
    res, _ = publish(app, source_doc_ids="IT-HR-105")
    assert res.status_code == 403 and "IT-HR-105" not in app.state.asked and [d["via"] for d in app.state.intake.denied] == ["upload"]


def test_the_number_of_sources_is_the_companys_setting(app, monkeypatch):
    limits = ingestion.request_policy
    monkeypatch.setattr(ingestion, "request_policy", lambda request, key: limits(request, key).model_copy(update={"sources_max_items": 1}) if key == "builder_limits" else limits(request, key))
    assert publish(app, source_doc_ids="IT-FIN-101")[0].status_code == 202
    assert issues(publish(app, source_doc_ids="IT-FIN-101,IT-HR-103")[0]) == ["DATA:INVALID_VALUE:source_doc_ids"]
