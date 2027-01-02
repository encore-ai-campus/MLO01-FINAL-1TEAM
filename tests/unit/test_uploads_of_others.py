"""남이 올린 작업을 누가 보는지(업로드 명세 4.1): `view_uploads` 가 닿는 작업은 처리 여부와 장애를 보고, 문서까지는 그 문서를 볼 수 있을 때만. 닿지 않는 작업은 없는 작업과 같은 답. 조회와 SSE 가 같은 규칙."""
import json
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
    """(상태, 문서까지 보이는지나 오류 본문에서 요청 번호를 뺀 것) — 조회와 SSE."""
    out = []
    for path in (f"{URL}/{job_id}", f"{URL}/{job_id}/events"):
        r = request(app, "GET", path)
        if r.status_code == 200:
            view = json.loads(next(line[5:] for line in r.text.splitlines() if line.startswith("data:"))) if path.endswith("events") else r.json()
            out.append((200, view["doc_id"] is not None))
        else:
            out.append((r.status_code, {k: v for k, v in r.json()["error"].items() if k != "trace_id"}))
    return out


def given(role, scope):
    return feature_rules((role, scope, ["view_uploads"]))


@pytest.mark.parametrize("ctx, rules, seen, blind", [  # 문서까지, 처리 여부와 장애만
    (who("ADMIN", "HR"), None, ["공개", "인사 B"], ["재무 B", "인사 A", "법무 A", "문서 행 없음"]),
    (who("ADMIN", "HR"), feature_rules(), [], []),
    (who("COMPANY_ADMIN", "HR"), feature_rules(), JOBS, []),
    (who("DEPT_MANAGER", "HR"), None, [], []),
    (who("DEPT_MANAGER", "HR"), given("DEPT_MANAGER", "own_dept"), ["공개", "인사 B", "인사 A"], []),
    (who("DEPT_MANAGER", "FIN"), given("DEPT_MANAGER", "own_dept"), ["재무 B"], []),  # 공개 문서는 보이지만 소관이 인사팀
    (who("DEPT_MANAGER", None), given("DEPT_MANAGER", "own_dept"), [], []),
    (who("EMPLOYEE", "HR"), given("EMPLOYEE", "own_dept"), ["공개", "인사 B"], ["인사 A"]),
    (who("EMPLOYEE", "FIN"), given("EMPLOYEE", ["HR", "LGL"]), ["공개"], ["인사 B", "인사 A", "법무 A"]),
], ids=["시스템 관리자", "일을 뺀 시스템 관리자", "전사 관리자", "부서 관리자 기본", "인사팀장 own_dept", "재무팀장 own_dept", "부서 모름", "인사팀 사원 own_dept", "재무팀 사원 부서 목록"])
def test_jobs_in_reach_show_the_document_only_when_it_is_in_sight(ctx, rules, seen, blind):
    app, _ = app_with(rules)
    act_as(app, ctx)
    missing = answers(app, uuid.uuid4())
    assert [status for status, _ in missing] == [404, 404]
    got = {doc: answers(app, job_of(app, doc).job_id) for doc in JOBS}
    assert got == {doc: [(200, doc in seen)] * 2 if doc in (*seen, *blind) else missing for doc in JOBS}


def test_the_job_opens_the_door_without_an_upload_rule():
    app, _ = app_with(given("EMPLOYEE", "all"), NO_UPLOADS)
    act_as(app, who("EMPLOYEE", "FIN"))
    assert [answers(app, job_of(app, doc).job_id)[0] for doc in JOBS] == [(200, True)] * 2 + [(200, False)] * 4
    act_as(app, who("DEPT_MANAGER", "FIN"))  # 둘 다 없음: 작업이 있든 없든 같은 403
    refused = answers(app, uuid.uuid4())
    assert [(status, error["code"]) for status, error in refused] == [(403, "ROLE_REQUIRED")] * 2
    assert all(answers(app, job_of(app, doc).job_id) == refused for doc in JOBS)


@pytest.mark.parametrize("doc", JOBS)
def test_the_uploader_always_sees_the_own_job(doc):
    app, _ = app_with(feature_rules())
    act_as(app, who("EMPLOYEE", "FIN"))
    assert answers(app, job_of(app, doc, uploader=1).job_id) == [(200, True)] * 2


def test_a_job_without_its_document_tells_the_trouble_and_nothing_about_the_document():
    """시스템 관리자가 보는 다른 부서 A급의 실패한 작업: 어느 문서인지와 내용의 단서만 빠짐."""
    app, _ = app_with()
    job = job_of(app, "법무 A", status="failed")
    job.doc_version, job.version_id, job.warnings, job.reject_reason, job.trace_id = "v1.2", str(uuid.uuid4()), ["WARN:PII_IN_REASON:phone_number"], "사유", "adm-1"
    job.errors = ["OPS:STORE_ACCESS", "TEMP:RETRY_EXHAUSTED:TEMP:EMBED_TIMEOUT", "DATA:CONVERT_FAILED", "DATA:ACL_CHANGED", "DATA:PII_IN_HEADER:title:phone_number"]
    act_as(app, who("COMPANY_ADMIN", "HR"))
    whole = request(app, "GET", f"{URL}/{job.job_id}").json()
    act_as(app, who("ADMIN", "HR"))
    blind = request(app, "GET", f"{URL}/{job.job_id}").json()
    assert blind == whole | {"doc_id": None, "doc_version": None, "version_id": None, "warnings": [], "errors": [*job.errors[:3], "DATA:HIDDEN"]}
    assert (blind["status"], blind["trace_id"], blind["accepted_at"]) == ("failed", "adm-1", job.accepted_at)


@pytest.mark.parametrize("ctx, rules, uploader, shown", [
    (who("ADMIN", "FIN"), None, 9, ["재무 B", None]), (who("ADMIN", "FIN"), None, 1, ["재무 B"] * 2), (who("DEPT_MANAGER", "FIN"), given("DEPT_MANAGER", "own_dept"), 9, ["재무 B"])])
def test_the_stream_follows_the_document_as_it_changes(monkeypatch, ctx, rules, uploader, shown):
    """SSE 를 보는 사이 법무팀 A급이 된 문서: 시스템 관리자에게는 문서가 빠지고, 올린 본인에게는 끝까지, 재무팀장에게는 닿지 않게 되어 닫힘."""
    monkeypatch.setattr(ingestion, "POLL_S", 0)
    app, docs = app_with(rules)
    act_as(app, ctx)
    job = job_of(app, "재무 B", uploader, status="accepted")
    real, calls = app.state.intake.get, []

    async def get(job_id):
        calls.append(job_id)
        if len(calls) == 2:
            docs["재무 B"], job.status = DocInfo("LGL", ("LGL",), "A"), "pending_review"
        return await real(job_id)
    app.state.intake.get = get
    r = request(app, "GET", f"{URL}/{job.job_id}/events")
    assert [json.loads(line[5:])["doc_id"] for line in r.text.splitlines() if line.startswith("data:")] == shown


def _on_next_poll(monkeypatch, change):
    """첫 이벤트 뒤 다음 판정 직전(`asyncio.sleep`)에 `change()` 를 한 번 실행."""
    done = False

    async def sleep(_delay):
        nonlocal done
        if not done:
            done = True
            change()
    monkeypatch.setattr(ingestion.asyncio, "sleep", sleep)


def test_the_stream_closes_when_view_uploads_is_revoked_midstream(monkeypatch):
    """열린 SSE 도중 `view_uploads` 를 거두면 다음 판정에서 스트림이 닫힘."""
    app, _ = app_with()
    act_as(app, who("ADMIN", "HR"))
    job = job_of(app, "재무 B", uploader=9, status="accepted")

    def revoke():
        app.state.settings_snapshot = settings_snapshot(feature_permissions=feature_rules())
        job.status = "published"
    _on_next_poll(monkeypatch, revoke)
    r = request(app, "GET", f"{URL}/{job.job_id}/events")
    assert [json.loads(line[5:])["status"] for line in r.text.splitlines() if line.startswith("data:")] == ["accepted"]


def test_the_stream_masks_the_document_when_view_policy_narrows_midstream(monkeypatch):
    """열린 SSE 도중 문서 보기 규칙을 좁히면 다음 이벤트부터 가린 본문이 나감."""
    app, _ = app_with()
    act_as(app, who("ADMIN", "FIN"))
    job = job_of(app, "재무 B", uploader=9, status="accepted")
    job.warnings = ["WARN:PII_IN_REASON:phone_number"]
    narrowed = DEFAULTS["document_view_permissions"].model_copy(update={"rules": ()})

    def narrow():
        app.state.settings_snapshot = settings_snapshot(document_view_permissions=narrowed)
        job.status = "published"
    _on_next_poll(monkeypatch, narrow)
    r = request(app, "GET", f"{URL}/{job.job_id}/events")
    events = [json.loads(line[5:]) for line in r.text.splitlines() if line.startswith("data:")]
    assert [(e["status"], e["doc_id"], e["warnings"]) for e in events] == [
        ("accepted", "재무 B", ["WARN:PII_IN_REASON:phone_number"]),
        ("published", None, []),
    ]


@pytest.mark.parametrize("ctx, rules, uploader, expected_status, expected_reason, doc_reads, reason_reads", [
    (who("DEPT_MANAGER", "HR"), None, 9, 404, None, 0, 0),
    (who("DEPT_MANAGER", "HR"), given("DEPT_MANAGER", "own_dept"), 9, 404, None, 1, 0),
    (who("ADMIN", "HR"), None, 9, 200, None, 1, 0),
    (who("COMPANY_ADMIN", "HR"), None, 9, 200, None, 0, 0),
    (who("DEPT_MANAGER", "HR"), None, 1, 200, None, 1, 0),
    (who("DEPT_MANAGER", "FIN"), None, 1, 200, "사유", 1, 1),
], ids=["권한없는남", "타부서위임남", "관리자남", "전사관리자남", "열람불가본인", "열람가능본인"])
def test_reject_reason_and_doc_lookup_only_run_when_needed(ctx, rules, uploader, expected_status, expected_reason, doc_reads, reason_reads):
    """반려 사유는 열람 가능한 올린 본인에게만 읽고, 문서 행은 본문당 많아야 한 번만 읽음."""
    app, docs = app_with(rules)
    counts = {"doc": 0, "reason": 0}

    async def lookup(doc_id):
        counts["doc"] += 1
        return docs.get(doc_id)

    real_reason = app.state.intake.reject_reason

    async def reject_reason(job):
        counts["reason"] += 1
        return await real_reason(job)

    app.state.lookup_doc = lookup
    app.state.intake.reject_reason = reject_reason
    job = job_of(app, "재무 B", uploader=uploader, status="rejected")
    job.reject_reason = "사유"
    job.version_head = "---\nsecurity_level: B\nallowed_depts: [FIN]\ndoc_type: official_policy\n---\n"
    act_as(app, ctx)
    r = request(app, "GET", f"{URL}/{job.job_id}")
    assert r.status_code == expected_status
    if expected_status == 200:
        assert r.json()["reject_reason"] == expected_reason
    assert (counts["doc"], counts["reason"]) == (doc_reads, reason_reads)


def test_exact_operational_codes_hide_suffixed_variants():
    """정확 일치 대상 네 코드 뒤에 다른 글자가 붙으면 `DATA:HIDDEN` 으로 가림."""
    app, _ = app_with()
    job = job_of(app, "법무 A", status="failed")
    exact = ["DATA:SOURCE_MISSING", "DATA:CHECKSUM_MISMATCH", "DATA:EMBED_TOKEN_LIMIT", "DATA:TOO_MANY_CHUNKS"]
    prefixes = ["OPS:TIMEOUT", "TEMP:DOWN", "DATA:CONVERT_EMPTY", "DATA:CLASSIFY_UNKNOWN"]
    suffixed = [f"{code}_X" for code in exact]
    job.errors = [*exact, *prefixes, *suffixed]
    act_as(app, who("ADMIN", "HR"))
    blind = request(app, "GET", f"{URL}/{job.job_id}").json()
    assert blind["errors"] == [*exact, *prefixes, "DATA:HIDDEN"]


def test_the_stream_closes_when_role_loses_view_uploads_midstream(monkeypatch):
    """열린 SSE 도중 계정의 역할이 `view_uploads` 없는 역할로 바뀌면 다음 판정에서 스트림이 닫힘."""
    app, _ = app_with()
    act_as(app, who("ADMIN", "HR"))
    job = job_of(app, "재무 B", uploader=9, status="accepted")

    def demote():
        act_as(app, who("EMPLOYEE", "HR"))
        job.status = "published"
    _on_next_poll(monkeypatch, demote)
    r = request(app, "GET", f"{URL}/{job.job_id}/events")
    assert [json.loads(line[5:])["status"] for line in r.text.splitlines() if line.startswith("data:")] == ["accepted"]


@pytest.mark.parametrize("next_ctx", [who("ADMIN", "HR", status="REJECTED"), None], ids=["계정거절", "비로그인전환"])
def test_the_stream_closes_when_account_is_disabled_midstream(monkeypatch, next_ctx):
    """열린 SSE 도중 계정이 꺼지거나 인증이 풀리면 작업 조회 전에 스트림이 닫힘."""
    from rag_shared.auth_context import get_auth_context

    app, _ = app_with()
    act_as(app, who("ADMIN", "HR"))
    job = job_of(app, "재무 B", uploader=9, status="accepted")
    real, gets = app.state.intake.get, 0

    async def get(job_id):
        nonlocal gets
        gets += 1
        return await real(job_id)
    app.state.intake.get = get

    def disable():
        if next_ctx is None:
            app.dependency_overrides.pop(get_auth_context, None)
        else:
            act_as(app, next_ctx)
        job.status = "published"
    _on_next_poll(monkeypatch, disable)
    r = request(app, "GET", f"{URL}/{job.job_id}/events")
    assert [json.loads(line[5:])["status"] for line in r.text.splitlines() if line.startswith("data:")] == ["accepted"]
    assert gets == 1  # 인증이 먼저 막혀 두 번째 작업 조회를 하지 않음


def test_the_stream_closes_when_job_disappears_midstream(monkeypatch):
    """열린 SSE 도중 작업이 사라지면(보관 기간 만료 등) 옛 작업을 이어 쓰지 않고 닫힘."""
    app, _ = app_with()
    act_as(app, who("ADMIN", "HR"))
    job = job_of(app, "재무 B", uploader=9, status="accepted")
    _on_next_poll(monkeypatch, lambda: app.state.intake.jobs.pop(job.job_id, None))
    r = request(app, "GET", f"{URL}/{job.job_id}/events")
    assert [json.loads(line[5:])["status"] for line in r.text.splitlines() if line.startswith("data:")] == ["accepted"]


def test_view_uploads_masks_version_when_version_header_is_unseen():
    """문서 행이 현재 C급이어도 생성된 판 머리말이 A급·타 부서면 남의 작업 조회에서 문서 정보를 가림."""
    app, _ = app_with()
    job = job_of(app, "공개", uploader=9, status="pending_review")
    job.version_id = str(uuid.uuid4())
    job.doc_version = "v2.0"
    job.warnings = ["WARN:PII_IN_HEADER:title:phone_number"]
    job.version_head = "---\nsecurity_level: A\nallowed_depts: [LGL]\ndoc_type: official_policy\n---\n"
    act_as(app, who("ADMIN", "HR"))
    masked = request(app, "GET", f"{URL}/{job.job_id}").json()
    assert (masked["doc_id"], masked["doc_version"], masked["version_id"], masked["warnings"]) == (None, None, None, [])
    act_as(app, who("COMPANY_ADMIN", "HR"))
    full = request(app, "GET", f"{URL}/{job.job_id}").json()
    assert (full["doc_id"], full["doc_version"], full["warnings"]) == ("공개", "v2.0", ["WARN:PII_IN_HEADER:title:phone_number"])
