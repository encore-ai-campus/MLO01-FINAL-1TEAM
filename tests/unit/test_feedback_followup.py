"""신고 상세 · 처리 · Golden QA 후보 내보내기(9경로 계획 B.2) 중 DB 없이 볼 수 있는 규칙: 전이 표 · 후보 가드 · 답변 가림 ·
근거 모양 · 거부 감사 · 문항 키 · CSV, 그리고 세 경로의 응답이 OpenAPI 와 맞는지."""
import asyncio
import csv
import io
from datetime import UTC, date, datetime
from uuid import UUID

import pytest
from asgi_client import request
from fakes import settings_snapshot
from feature_rules import feature_rules, without

from readers import default_reader
from rag_api.auth.context import AuthContext
from rag_api.contracts.feedback_review import FeedbackUpdateRequest, GoldenExportQuery
from rag_api.feedback import detail, export, process, review
from rag_api.feedback.review import UNVERIFIED, Judgment
from rag_api.main import create_app
from rag_shared.auth_context import get_auth_context
from rag_shared.cleanse import PII_BLOCK
from rag_shared.errors import ApiError
from rag_shared.policy_settings import DEFAULTS, parse_setting

AT = datetime(2026, 12, 20, 3, tzinfo=UTC)
ADMIN = UUID(int=1)
FEEDBACK = UUID("8d5a3582-4f16-4298-91f7-25b4e95123ba")
VISIBLE_C = Judgment("visible", ("C", "C"))
DENIED_B = Judgment("denied", ("B", "B"), "dept_forbidden")
DENIED_A = Judgment("denied", ("C", "A"), "grade_a_denied")
UNREADABLE = Judgment("denied", reason="header_unreadable")


def feedback(kind="error_report", status="open", golden=False, note=None):
    return {"feedback_id": FEEDBACK, "created_at": AT, "feedback_type": kind, "review_status": status,
            "resolution_note": note, "resolved_by": None, "resolved_at": None, "is_golden_candidate": golden,
            "golden_candidate_at": AT if golden else None, "evidence_label": None, "useful_chunk_ids": None, "labeled_by": None, "labeled_at": None}


def cite(doc_id="D-1", judgment=VISIBLE_C, version="v1.0", current=True):
    row = {"doc_id": doc_id, "doc_version": version, "is_current": current, "dept_owner": "HR", "title": "t",
           "cited_version_id": UUID(int=9), "security_level": "C", "head": None if current else "---\nsecurity_level: C\n---\n"}
    return f"{doc_id}::{version}::c001", row, judgment


def admin() -> AuthContext:
    return AuthContext(principal_type="user", user_id=ADMIN, status="ACTIVE", role="ADMIN", dept_code="FIN",
                       active_pack="it_service", snapshot_at=AT)


POLICY = DEFAULTS["feedback_policy"]
PII = DEFAULTS["input_pii_policy"]
CALLER = detail.Caller(default_reader(admin()), {}, "adm-t", None, "all", POLICY, DEFAULTS["input_pii_policy"], (), split=lambda version: {})


def conflict(call) -> str:
    with pytest.raises(ApiError) as caught:
        call()
    assert caught.value.http_status == 409 and caught.value.code == "CONFLICT"
    return caught.value.extra["detail"]["reason"]


def body(**fields) -> FeedbackUpdateRequest:
    return FeedbackUpdateRequest.model_validate(fields)


def test_which_changes_finish_a_report():
    """검토 중과 메모는 끝내기가 아님. 끝 상태에서 빼 두고 더 갈 곳이 없게 적은 상태는 끝내기."""
    assert {status: process.finishes({"review_status": status}, POLICY) for status in ("in_review", "resolved", "dismissed")} == {"in_review": False, "resolved": True, "dismissed": True}
    assert not process.finishes({"resolution_note": "n"}, POLICY) and not process.finishes({}, POLICY)
    dead_end = parse_setting("feedback_policy", {"transitions": {"open": ["resolved", "in_review"], "in_review": ["dismissed"], "resolved": []}, "final_states": ["dismissed"]})
    assert {status: process.finishes({"review_status": status}, dead_end) for status in ("in_review", "resolved")} == {"in_review": False, "resolved": True}


@pytest.mark.parametrize("current, wanted", [
    ("open", "in_review"), ("open", "resolved"), ("open", "dismissed"), ("in_review", "resolved"), ("in_review", "dismissed"),
])
def test_allowed_transitions(current, wanted):
    changes = process.process_changes(feedback(status=current), {"review_status": wanted}, AT, CALLER)
    closing = {"resolved_by": ADMIN, "resolved_at": AT} if wanted in POLICY.final_states else {}
    assert changes == {"review_status": wanted, **closing}


def test_rejected_transitions_and_unchanged_requests():
    assert conflict(lambda: process.process_changes(feedback(status="in_review"), {"review_status": "open"}, AT, CALLER)) \
        == "FEEDBACK_TRANSITION_INVALID"
    for status in POLICY.final_states:
        for requested in ({"review_status": "open"}, {"review_status": "in_review"}, {"resolution_note": "new"}):
            assert conflict(lambda: process.process_changes(feedback(status=status), requested, AT, CALLER)) == "FEEDBACK_CLOSED"
        # 같은 값은 바뀐 것이 없어 200(끝 상태도)
        assert process.process_changes(feedback(status=status, note="n"), {"review_status": status, "resolution_note": "n"},
                                       AT, CALLER) == {}
    for requested in ({"review_status": "resolved"}, {"resolution_note": "memo"}):
        assert conflict(lambda: process.process_changes(feedback(kind="like"), requested, AT, CALLER)) == "LIKE_NOT_REVIEWABLE"
    assert process.process_changes(feedback(kind="like"), {"review_status": "open"}, AT, CALLER) == {}
    assert process.process_changes(feedback(note="old"), {"resolution_note": None}, AT, CALLER) == {"resolution_note": None}


def test_transition_table_follows_the_setting():
    """전이 표를 좁히면 그 전이는 409 FEEDBACK_TRANSITION_INVALID(지금 오류 꼴), 남긴 전이는 그대로."""
    narrow = parse_setting("feedback_policy", {"transitions": {"open": ["in_review"], "in_review": ["resolved", "dismissed"]}})
    caller = detail.Caller(default_reader(admin()), {}, "adm-t", None, "all", narrow, DEFAULTS["input_pii_policy"], (), split=lambda version: {})
    assert conflict(lambda: process.process_changes(feedback(), {"review_status": "resolved"}, AT, caller)) \
        == "FEEDBACK_TRANSITION_INVALID"
    assert process.process_changes(feedback(), {"review_status": "in_review"}, AT, caller) == {"review_status": "in_review"}


def test_resolution_note_blocks_the_setting_pii_types():
    """처리 메모는 요청에 고정한 설정 input_pii_policy.block_types 로 막음: 연락처를 막으면 400(DB 전), 기본값은 가림 경고."""
    app = create_app()
    app.state.pool, app.state.split_version = None, None
    ctx = admin()

    async def auth():
        return ctx

    app.dependency_overrides[get_auth_context] = auth
    phone = parse_setting("input_pii_policy", {"block_types": [*sorted(PII_BLOCK), "phone_number"], "mask_types": ["salary"]})
    app.state.settings_snapshot = settings_snapshot(input_pii_policy=phone, departments={})
    res = request(app, "PATCH", f"/admin/v1/feedback/{FEEDBACK}", json={"resolution_note": "담당자 010-1234-5678 확인"})
    assert res.status_code == 400 and res.json()["error"]["field"] == "resolution_note"
    assert res.json()["error"]["issues"] == ["DATA:PII_IN_REASON:phone_number"]


def test_requested_fields():
    COMMENT_MAX = DEFAULTS["request_limits"].feedback_comment_max_chars
    with pytest.raises(ValueError):
        FeedbackUpdateRequest.model_validate({})
    with pytest.raises(ValueError):
        FeedbackUpdateRequest.model_validate({"review_status": None, "is_golden_candidate": None})
    with pytest.raises(ValueError):
        FeedbackUpdateRequest.model_validate({"is_golden_candidate": True, "extra": 1})
    assert len(body(resolution_note="가" * COMMENT_MAX).resolution_note) == COMMENT_MAX  # 처리 메모는 상한까지 받음
    with pytest.raises(ValueError):
        body(resolution_note="가" * (COMMENT_MAX + 1))
    assert process.requested_process(body(is_golden_candidate=True), None) == {}
    assert process.requested_process(body(resolution_note="  "), "") == {"resolution_note": None}
    assert process.requested_process(body(review_status="resolved", resolution_note="m"), "m") == {
        "review_status": "resolved", "resolution_note": "m"}


def test_golden_candidate_guard():
    on = {"is_golden_candidate": True, "golden_candidate_at": AT}
    for cited in ([cite()], [cite(judgment=DENIED_A), cite("D-2", DENIED_B)]):  # 못 보는 A · B 도 표시는 받음(수동 평가셋)
        assert process.golden_changes(feedback(), True, cited, AT) == on
    for cited in ([], [cite(), cite("D-2", UNVERIFIED)], [cite(judgment=UNREADABLE)]):
        assert conflict(lambda: process.golden_changes(feedback(), True, cited, AT)) == "GOLDEN_EVIDENCE_UNVERIFIED"
    assert process.golden_changes(feedback(golden=True), True, [], AT) == {}  # 그대로면 표시 시각도 그대로
    assert process.golden_changes(feedback(golden=True), False, [], AT) == {"is_golden_candidate": False,
                                                                            "golden_candidate_at": None}
    assert process.golden_changes(feedback(kind="like", status="resolved"), True, [cite()], AT) == on
    assert process.golden_changes(feedback(), None, [], AT) == {}


def loaded(*cited, answer="저장 답변"):
    row = {**feedback(), "dept_code": "HR", "query_text": "q", "answer_trace_id": None, "comment": None, "reporter_id": None, "reporter_name": None,
           "answer_snapshot": answer, "cited_chunk_ids": [c[0] for c in cited]}
    bodies = {c[0]: {"raw_markdown": "---\nsecurity_level: C\neffective_from: 2026-13-45\n---\n본문 앞\n\n조각 글\n", "section_path": "제1조",
                     "content": "조각 글"} for c in cited if c[2].state == "visible"}
    return detail.Loaded(row, list(cited), bodies)


def test_answer_masking_and_evidence_shapes():
    fields = detail.detail_fields(loaded(cite(), cite("D-2", DENIED_B)), {"HR": "인사"}, ())
    assert fields["answer"] == "저장 답변"
    assert [e.model_dump() for e in fields["evidence"]] == [
        {"chunk_id": "D-1::v1.0::c001", "visible": True, "doc_id": "D-1", "doc_version": "v1.0", "is_current": True,
         "section_path": "제1조", "text": "조각 글"},
        {"chunk_id": "D-2::v1.0::c001", "visible": False, "dept_owner": "HR", "dept_name": "인사"},
    ]
    for hiding in (DENIED_A, UNREADABLE, UNVERIFIED):
        fields = detail.detail_fields(loaded(cite(), cite("D-2", hiding)), {}, ())
        assert fields["answer"] is None
        assert fields["evidence"][1].model_dump() == {"chunk_id": "D-2::v1.0::c001", "visible": False}
    gone = loaded(cite())
    gone.bodies["D-1::v1.0::c001"] = {**gone.bodies["D-1::v1.0::c001"], "content": None, "section_path": None}
    assert detail.detail_fields(gone, {}, ())["evidence"][0].text is None  # 정리된 조각: 위치 못 찾음


def test_denial_audit_once_per_document(monkeypatch):
    written = []
    monkeypatch.setattr(detail, "audit_later", lambda pool, trace, actor, detail_json, ip, action="acl_denied": action == "acl_denied" and written.append(detail_json))
    ctx = admin()
    detail.audit_reading(None, loaded(cite(), cite("D-2", DENIED_A, "v0.9", current=False), cite("D-2", DENIED_B),
                                      cite("D-3", UNVERIFIED), cite("D-4", UNREADABLE, "v0.1", current=False)),
                         detail.Caller(default_reader(ctx), {}, "adm-t", None, "all", POLICY, DEFAULTS["input_pii_policy"], (), split=lambda version: {}))
    assert written == [
        {"doc_id": "D-2", "trace_id": "adm-t", "actor_role": "admin", "reason": "grade_a_denied", "via": "feedback",
         "doc_version": "v0.9"},
        {"doc_id": "D-4", "trace_id": "adm-t", "actor_role": "admin", "reason": "header_unreadable", "via": "feedback",
         "doc_version": "v0.1"},
    ]


def test_a_view_is_recorded_once_per_version_whose_text_was_shown(monkeypatch):
    """한 문서의 두 판은 두 줄, 한 판의 두 조각은 한 줄. 글을 못 찾은 조각 · 번호 없는 근거 · 못 보는 인용은 없음. 지난 판의 등급은 머리말, 못 읽으면 A."""
    written = []
    monkeypatch.setattr(detail, "audit_later", lambda pool, trace, actor, detail_json, ip, action="acl_denied": action == "doc_view" and written.append((actor, ip, detail_json)))

    def cited(doc, n, *, chunk="c001", current=True, head=None, judgment=VISIBLE_C):
        chunk_id, row, _ = cite(doc, judgment, f"v{n}.0", current)
        return chunk_id.replace("c001", chunk), row | {"cited_version_id": UUID(int=n), "head": head}, judgment
    past = [cited("D-1", 1, current=False, head="---\nsecurity_level: B\n---\n"), cited("D-1", 2, current=False, head="깨진 머리말")]
    gone, unnumbered = cited("D-5", 5), (None, *cited("D-6", 6)[1:])
    seen = loaded(cited("D-1", 3), cited("D-1", 3, chunk="c002"), *past, gone, cited("D-7", 7, judgment=DENIED_B), unnumbered)
    seen.row["feedback_id"] = FEEDBACK
    seen.bodies = {chunk_id: {"content": None if chunk_id == gone[0] else "글"} for chunk_id, _, judgment in seen.cited if chunk_id and judgment is VISIBLE_C}
    detail.audit_reading(None, seen, CALLER)
    assert [d[2]["security_level"] for d in written] == ["C", "B", "A"] and {d[:2] for d in written} == {(ADMIN, None)}
    assert written[0][2] == {"doc_id": "D-1", "version_id": str(UUID(int=3)), "doc_version": "v3.0", "security_level": "C", "via": "feedback", "other_dept": True, "feedback_id": str(FEEDBACK), "trace_id": "adm-t"}


def test_export_selection_keys_and_csv():
    levels = POLICY.golden_export_levels
    assert export.exportable([cite(), cite("D-2", Judgment("visible", ("D", "C")))], levels)
    assert not export.exportable([cite(), cite("D-2", Judgment("visible", ("D", "C")))], ("C",))  # 설정 [C]: D 인용은 안 나감
    assert not export.exportable([cite(judgment=Judgment("visible", ("A", "A")))], ("A", "C", "D"))  # A 는 규칙 ① 로 늘 뺌
    for cited in ([], [cite(), cite("D-2", Judgment("visible", ("B", "C")))], [cite(judgment=Judgment("visible", ("C", "B")))],
                  [cite(), cite("D-2", DENIED_B)], [cite(), cite("D-2", UNVERIFIED)], [cite(judgment=UNREADABLE)]):
        assert not export.exportable(cited, levels)
    row = {"feedback_id": FEEDBACK, "feedback_type": "like", "dept_code": "FIN", "knowledge_pack": "it_service",
           "query_text": "=SUM(A1)"}
    case = export.golden_case(row, [cite("D-1"), cite("D-2"), cite("D-1", version="v0.9")], PII)
    assert case.model_dump(mode="json") == {
        "id": f"GQA-FB-{FEEDBACK}", "category": None, "mode": "qa", "actor_dept": "FIN", "pack": "it_service",
        "query": "=SUM(A1)", "expected_doc_ids": ["D-1", "D-2"], "expected_behavior": "answer_with_citation",
        "expected_answer_points": [], "source_feedback_id": str(FEEDBACK)}
    assert export.golden_case({**row, "feedback_type": "error_report"}, [cite()], PII).expected_behavior is None
    told = {**row, "query_text": "900101-1234567 탁봄 매니저 연봉 5,200만 원이 맞나요?"}  # 질문을 가리지 않는 회사여도 파일에는 가려서 냄
    for changes, pay in (({}, "5,200만 원"), ({"questions": "mask"}, "5,200만 원"), ({"person_titles": ["매니저"]}, "●●●●●● ●")):
        assert export.golden_case(told, [cite()], parse_setting("input_pii_policy", changes)).query == f"●●●●●●-●●●●●●● 탁봄 매니저 연봉 {pay}이 맞나요?"
    file = asyncio.run(export.write_cases([case]))
    raw = file.read()
    file.close()
    assert raw.startswith(b"\xef\xbb\xbf")
    rows = list(csv.reader(io.StringIO(raw.decode("utf-8-sig"))))
    assert rows == [list(export.CSV_HEADER),
                    [f"GQA-FB-{FEEDBACK}", "", "qa", "FIN", "it_service", "'=SUM(A1)", "D-1|D-2", "answer_with_citation", "",
                     str(FEEDBACK)]]
    assert export.csv_filename(None, None) == "golden_candidates_all_all.csv"
    assert export.csv_filename(datetime(2026, 12, 1).date(), None) == "golden_candidates_2026-12-01_all.csv"


def test_export_rejects_reversed_window():
    class NoDb:
        def acquire(self):
            raise AssertionError("기간 검사 전에 DB 연결")

    with pytest.raises(ApiError) as caught:  # DB 없이 422 가 먼저
        asyncio.run(export.golden_cases(NoDb(), CALLER, GoldenExportQuery.model_validate({"from": "2026-12-02", "to": "2026-12-01"})))
    assert (caught.value.http_status, caught.value.extra) == (422, {"field": "to"})
    assert export._window(review.Sql("TRUE"), datetime(2026, 12, 1).date(), datetime(2026, 12, 1).date()).args[-2:] == (
        datetime(2026, 11, 30, 15, tzinfo=UTC), datetime(2026, 12, 1, 15, tzinfo=UTC))
    # 못 쓰는 날짜 바로 옆은 그대로 구간이 됨
    assert export._window(review.Sql("TRUE"), date(1, 1, 2), date(9999, 12, 30)).args[-2:] == (
        datetime(1, 1, 1, 15, tzinfo=UTC), datetime(9999, 12, 30, 15, tzinfo=UTC))
    neighbors = GoldenExportQuery.model_validate({"from": "0001-01-02", "to": "9999-12-30"})
    with pytest.raises(AssertionError, match="기간 검사 전에 DB 연결"):  # 날짜 검사를 지나 DB 연결까지 감
        asyncio.run(export.golden_cases(NoDb(), CALLER, neighbors))


def test_export_rejects_unconvertible_dates_before_db():
    """0001-01-01 · 9999-12-31 은 from · to 어느 쪽이든 DB 연결 · `golden_export` 감사 전에 422, field 는 준 쪽(둘 다 못 쓰면 from)."""
    acquired = []

    class CountingPool:
        def acquire(self):
            acquired.append(1)
            raise AssertionError("날짜 검사 전에 DB 연결")

    app = create_app()
    app.state.pool, app.state.active_pack = CountingPool(), "it_service"
    app.state.split_version = None

    async def auth():
        return admin()

    app.dependency_overrides[get_auth_context] = auth
    cases = [({field: day}, field) for field in ("from", "to") for day in ("0001-01-01", "9999-12-31")]
    cases.append(({"from": "0001-01-01", "to": "9999-12-31"}, "from"))
    for params, field in cases:
        for fmt in ("json", "csv"):
            got = request(app, "GET", "/admin/v1/feedback/golden-candidates/export", params={**params, "format": fmt})
            error = got.json()["error"]
            assert (got.status_code, error["code"], error["field"]) == (422, "VALIDATION_FAILED", field), (params, fmt, got.text)
            assert "Content-Disposition" not in got.headers
    assert acquired == []


def test_routes_match_openapi(monkeypatch):
    """세 경로의 응답(근거 세 모양 · 경고 · CSV)이 OpenAPI 와 맞고 성공 응답은 캐시 금지."""
    app = create_app()
    app.state.pool, app.state.active_pack = None, "it_service"
    app.state.split_version = None
    ctx = admin()

    async def auth():
        return ctx

    app.dependency_overrides[get_auth_context] = auth
    shown = loaded(cite(), cite("D-2", DENIED_B), cite("D-3", DENIED_A))

    async def get_feedback(pool, feedback_id, caller):
        return detail.FeedbackDetailResponse(**detail.detail_fields(shown, caller.departments, caller.hide_levels), trace_id=caller.trace_id)

    async def update_feedback(pool, feedback_id, body, caller):
        return process.FeedbackUpdateResponse(**detail.detail_fields(shown, caller.departments, caller.hide_levels),
                                              warnings=["WARN:PII_IN_REASON"], trace_id=caller.trace_id)

    async def golden_cases(pool, caller, query):
        return [export.golden_case({"feedback_id": FEEDBACK, "feedback_type": "error_report", "dept_code": None,
                                    "knowledge_pack": "base", "query_text": "q"}, [cite()], PII)]

    monkeypatch.setattr(detail, "get_feedback", get_feedback)
    monkeypatch.setattr(process, "update_feedback", update_feedback)
    monkeypatch.setattr(export, "golden_cases", golden_cases)
    path = f"/admin/v1/feedback/{FEEDBACK}"
    got = request(app, "GET", path)
    assert got.status_code == 200 and got.headers["Cache-Control"] == "private, no-store"
    assert [set(e) for e in got.json()["evidence"]] == [
        {"chunk_id", "visible", "doc_id", "doc_version", "is_current", "section_path", "text"},
        {"chunk_id", "visible", "dept_owner", "dept_name"}, {"chunk_id", "visible"}]
    assert got.json()["answer"] is None
    patched = request(app, "PATCH", path, json={"is_golden_candidate": True})
    assert patched.status_code == 200 and patched.json()["warnings"] == ["WARN:PII_IN_REASON"]
    assert list(patched.json())[-2:] == ["warnings", "trace_id"]
    assert request(app, "PATCH", path, json={}).status_code == 422
    assert request(app, "GET", "/admin/v1/feedback/not-a-uuid").status_code == 422
    exported = request(app, "GET", "/admin/v1/feedback/golden-candidates/export")
    assert exported.status_code == 200 and exported.headers["Cache-Control"] == "private, no-store"
    assert exported.json()["cases"][0]["id"] == f"GQA-FB-{FEEDBACK}"
    as_csv = request(app, "GET", "/admin/v1/feedback/golden-candidates/export", params={"format": "csv", "to": "2026-12-31"})
    assert as_csv.status_code == 200 and as_csv.headers["Cache-Control"] == "private, no-store"
    assert as_csv.headers["Content-Disposition"] == 'attachment; filename="golden_candidates_all_2026-12-31.csv"'
    assert as_csv.headers["content-type"] == "text/csv; charset=utf-8"
    for params in ({"format": "xml"}, {"from": "2026-12-1"}, {"to": "2026-02-30"}):
        assert request(app, "GET", "/admin/v1/feedback/golden-candidates/export", params=params).status_code == 422
    ctx = ctx.model_copy(update={"role": "DEPT_MANAGER"})
    refused = request(app, "GET", "/admin/v1/feedback/golden-candidates/export")
    assert (refused.status_code, refused.json()["error"]["code"]) == (403, "ROLE_REQUIRED")
    ctx = ctx.model_copy(update={"role": "ADMIN", "active_pack": "ecommerce"})
    assert request(app, "GET", "/admin/v1/feedback/golden-candidates/export").status_code == 503
    # 설정 feature_permissions 의 export_golden: 줄이 없으면 ADMIN 도 403, 다른 역할을 더하면 그 역할도 받음
    ctx = ctx.model_copy(update={"active_pack": "it_service"})
    for rules, role, status in ((without("export_golden"), "ADMIN", 403), (feature_rules(("DEPT_MANAGER", "all", ["export_golden"])), "DEPT_MANAGER", 200)):
        app.state.settings_snapshot = settings_snapshot(feature_permissions=rules)
        ctx = ctx.model_copy(update={"role": role})
        assert request(app, "GET", "/admin/v1/feedback/golden-candidates/export").status_code == status, role
