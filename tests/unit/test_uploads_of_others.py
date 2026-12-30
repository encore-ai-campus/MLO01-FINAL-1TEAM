"""남이 올린 작업을 누가 보는지(업로드 명세 4.1): `view_uploads` 가 문서의 소관 부서에 닿고 그 문서를 볼 수 있어야 함. 못 보는 작업은 없는 작업과 같은 답. 조회와 SSE 가 같은 규칙."""
import uuid

import pytest
from asgi_client import request
from fakes import settings_snapshot
from feature_rules import feature_rules
from test_ingestion import URL, act_as, add_job, make_app, who

from rag_pipeline import ingestion
from rag_pipeline.ingestion import DocInfo
from rag_shared.policy_settings import DEFAULTS

DOCS = {"공개": DocInfo("HR", ("ALL_EMP",), "C"), "재무 B": DocInfo("FIN", ("FIN",), "B"), "인사 B": DocInfo("HR", ("HR",), "B"),
        "인사 A": DocInfo("HR", ("HR",), "A"), "법무 A": DocInfo("LGL", ("LGL",), "A")}
JOBS = [*DOCS, "문서 행 없음"]
NO_UPLOADS = DEFAULTS["upload_review_permissions"].model_copy(update={"rules": ()})


def app_with(rules=None, uploads=None):
    app, docs = make_app(), dict(DOCS)

    async def lookup(doc_id):
        return docs.get(doc_id)
    app.state.lookup_doc = lookup
    app.state.settings_snapshot = settings_snapshot(**{key: value for key, value in (("feature_permissions", rules), ("upload_review_permissions", uploads)) if value is not None})
    return app, docs


def job_of(app, doc_id, uploader=9, status="published"):
    job = add_job(app, uploader=uploader, status=status)
    job.doc_id = doc_id
    return job


def answers(app, job_id) -> list:
    """(상태, 오류 본문에서 요청 번호를 뺀 것) — 조회와 SSE."""
    out = []
    for path in (f"{URL}/{job_id}", f"{URL}/{job_id}/events"):
        r = request(app, "GET", path)
        out.append((r.status_code, None if r.status_code == 200 else {k: v for k, v in r.json()["error"].items() if k != "trace_id"}))
    return out


def given(role, scope):
    return feature_rules((role, scope, ["view_uploads"]))


@pytest.mark.parametrize("ctx, rules, seen", [
    (who("ADMIN", "HR"), None, ["공개", "재무 B", "인사 B", "인사 A"]),
    (who("ADMIN", "HR"), feature_rules(), []),
    (who("COMPANY_ADMIN", "HR"), feature_rules(), JOBS),
    (who("DEPT_MANAGER", "HR"), None, []),
    (who("DEPT_MANAGER", "HR"), given("DEPT_MANAGER", "own_dept"), ["공개", "인사 B", "인사 A"]),
    (who("DEPT_MANAGER", "FIN"), given("DEPT_MANAGER", "own_dept"), ["재무 B"]),  # 공개 문서는 보이지만 소관이 인사팀
    (who("DEPT_MANAGER", None), given("DEPT_MANAGER", "own_dept"), []),
    (who("EMPLOYEE", "HR"), given("EMPLOYEE", "own_dept"), ["공개", "인사 B"]),
    (who("EMPLOYEE", "FIN"), given("EMPLOYEE", ["HR", "LGL"]), ["공개"]),
], ids=["시스템 관리자", "일을 뺀 시스템 관리자", "전사 관리자", "부서 관리자 기본", "인사팀장 own_dept", "재무팀장 own_dept", "부서 모름", "인사팀 사원 own_dept", "재무팀 사원 부서 목록"])
def test_only_the_jobs_of_documents_in_reach_and_in_sight(ctx, rules, seen):
    app, _ = app_with(rules)
    act_as(app, ctx)
    missing = answers(app, uuid.uuid4())
    assert [status for status, _ in missing] == [404, 404]
    got = {doc: answers(app, job_of(app, doc).job_id) for doc in JOBS}
    assert got == {doc: [(200, None)] * 2 if doc in seen else missing for doc in JOBS}


def test_the_job_opens_the_door_without_an_upload_rule():
    app, _ = app_with(given("EMPLOYEE", "all"), NO_UPLOADS)
    act_as(app, who("EMPLOYEE", "FIN"))
    assert [answers(app, job_of(app, doc).job_id)[0][0] for doc in JOBS] == [200, 200, 404, 404, 404, 404]
    act_as(app, who("DEPT_MANAGER", "FIN"))  # 둘 다 없음: 작업이 있든 없든 같은 403
    refused = answers(app, uuid.uuid4())
    assert [(status, error["code"]) for status, error in refused] == [(403, "ROLE_REQUIRED")] * 2
    assert all(answers(app, job_of(app, doc).job_id) == refused for doc in JOBS)


@pytest.mark.parametrize("doc", JOBS)
def test_the_uploader_always_sees_the_own_job(doc):
    app, _ = app_with(feature_rules())
    act_as(app, who("EMPLOYEE", "FIN"))
    assert answers(app, job_of(app, doc, uploader=1).job_id) == [(200, None)] * 2


@pytest.mark.parametrize("uploader, sent", [(9, 1), (1, 2)])
def test_the_stream_stops_when_the_document_goes_out_of_sight(monkeypatch, uploader, sent):
    """SSE 를 보는 사이 다른 부서 A급이 된 문서. 올린 본인에게는 끝까지."""
    monkeypatch.setattr(ingestion, "POLL_S", 0)
    app, docs = app_with()
    act_as(app, who("ADMIN", "HR"))
    job = job_of(app, "재무 B", uploader, status="accepted")
    real, calls = app.state.intake.get, []

    async def get(job_id):
        calls.append(job_id)
        if len(calls) == 2:
            docs["재무 B"], job.status = DocInfo("FIN", ("FIN",), "A"), "pending_review"
        return await real(job_id)
    app.state.intake.get = get
    r = request(app, "GET", f"{URL}/{job.job_id}/events")
    assert (r.status_code, r.text.count("event: status")) == (200, sent)
