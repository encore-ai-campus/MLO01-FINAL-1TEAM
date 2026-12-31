"""실행 중인 앱에서 요청 한도가 다음 요청부터 바뀌고(설정 스냅샷 교체), 한 요청은 처음 판으로 끝까지 가는지."""
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import UUID

import pytest
from asgi_client import post, request
from fakes import limited, settings_snapshot

from rag_api.adapters.rest import public
from rag_api.contracts.common import ApiError, Status
from rag_api.contracts.search import SearchResponse
from rag_api.main import create_app
from rag_api.ontology_requests.routes import require_requester
from rag_api.settings.departments import QADepartments
from rag_pipeline.main import create_app as create_pipeline
from rag_shared.auth_context import AuthContext, get_auth_context
from rag_shared.policy_settings import DEFAULTS, parse_setting, request_policy
from rag_shared.request_limits import current_limits

LIMITS = DEFAULTS["request_limits"]
SEARCH, ARCHIVE, QA = "/api/v1/search/documents", "/api/v1/search/archive", "/api/v1/qa/answers"


@pytest.fixture
def app():
    app = create_app()
    app.state.active_pack = "it_service"
    app.dependency_overrides[get_auth_context] = lambda: AuthContext(
        principal_type="user", user_id=UUID(int=1), status="ACTIVE", role="ADMIN", dept_code="FIN", active_pack="it_service",
        snapshot_at=datetime.now(UTC))
    app.state.split_version = None
    app.dependency_overrides[require_requester] = app.dependency_overrides[get_auth_context]  # 사전 변경 요청은 다른 역할의 기능
    return app


@pytest.fixture
def searched(app, monkeypatch):
    """검색 본체 대신 받은 본문을 적어 둠."""
    seen = []

    async def run_search(request, ctx, body, trace_id):
        seen.append(body)
        app.state.settings_snapshot = limited(search_query_max_chars=3)  # 요청 도중에 관리자가 값을 바꿈
        seen.extend([current_limits(), request_policy(request, "request_limits")])
        return SearchResponse(total=0, active_pack="it_service", documents=[], reference_templates=[], reference_cases=[],
                              term_cards=[], concepts=[], notices=[], related_laws=[], next_cursor=None, status=Status(),
                              trace_id=trace_id)
    monkeypatch.setattr(public, "run_search", run_search)
    return seen


def test_next_request_uses_the_new_limit_without_restart(app, searched):
    for snapshot, length, status in ((None, 200, 200), (limited(search_query_max_chars=300), 300, 200),
                                     (limited(search_query_max_chars=300), 301, 422), (limited(), 201, 422)):
        app.state.settings_snapshot = snapshot
        res = post(app, SEARCH, {"query": "가" * length})
        assert res.status_code == status, res.text
    assert res.json()["error"]["message"] == "body.query: String should have at most 200 characters"


def test_one_request_keeps_the_settings_it_started_with(app, searched):
    app.state.settings_snapshot = limited(search_limit_default=7)
    assert post(app, SEARCH, {"query": "가나다라"}).status_code == 200
    body, *after_change = searched
    assert body.limit == 7 and [limits.search_query_max_chars for limits in after_change] == [200, 200]  # 다른 정책도 읽는 고정된 판까지
    assert post(app, SEARCH, {"query": "가나다라"}).status_code == 422  # 다음 요청은 새 값


FOLLOWED = [
    ("POST", SEARCH, {"query": "가나다"}, "search_query_max_chars", "query"),
    ("POST", QA, {"question": "가나다"}, "qa_question_max_chars", "question"),
    ("POST", QA, {"question": "가", "previous_query": "가나다"}, "qa_previous_query_max_chars", "previous_query"),
    ("POST", QA, {"question": "가", "history": [{"role": "user", "content": "가나다"}]}, "qa_history_item_max_chars", "content"),
    ("POST", QA, {"question": "가", "history": [{"role": "user", "content": "가"}] * 3}, "qa_history_max_turns", "history"),
    ("POST", QA, {"question": "가", "doc_ids": ["A"] * 3}, "qa_doc_ids_max_items", "doc_ids"),
    ("POST", SEARCH, {"query": "가", "dept_filter": ["A"] * 3}, "search_dept_filter_max_items", "dept_filter"),
    ("POST", SEARCH, {"query": "가", "limit": 3}, "search_limit_max", "limit"),
    ("POST", ARCHIVE, {"query": "가", "limit": 3}, "archive_limit_max", "limit"),
    ("POST", "/api/v1/feedback", {"feedback_type": "error_report", "question": "가", "answer": "가나다"},
     "feedback_answer_max_chars", "answer"),
    ("POST", "/api/v1/feedback", {"feedback_type": "error_report", "question": "가", "comment": "가나다"},
     "feedback_comment_max_chars", "comment"),
    ("POST", "/api/v1/feedback", {"feedback_type": "like", "question": "가", "cited_chunk_ids": ["A::v1::c001"] * 3},
     "feedback_cited_chunk_ids_max_items", "cited_chunk_ids"),
    ("PATCH", f"/admin/v1/feedback/{UUID(int=5)}", {"resolution_note": "가나다"}, "feedback_comment_max_chars", "resolution_note"),
    ("POST", "/admin/v1/documents/D/expire", {"reason": "가나다"}, "reason_max_chars", "reason"),
    ("PUT", "/admin/v1/settings/policies/ontology_policy", {"version": 0, "value": {}, "reason": "가나다"}, "reason_max_chars", "reason"),
    ("PUT", "/admin/v1/departments/FIN/ojt-questions", {"questions": ["가나다"]}, "ojt_question_max_chars", "questions.0"),
    ("PUT", "/admin/v1/departments/FIN/ojt-questions", {"questions": ["가", "나", "다"]}, "ojt_dept_questions_max", "0~2개"),
    ("PUT", "/admin/v1/ojt/public-questions", {"questions": ["가", "나", "다"]}, "ojt_public_questions_max", "3~2개"),
    ("PUT", "/admin/v1/ojt/public-questions", {"questions": ["가"]}, "ojt_public_questions_min", "2~5개"),
    ("GET", "/admin/v1/documents?q=abc", None, "document_query_max_chars", "query.q"),
    ("GET", "/api/v1/laws?q=abc", None, "search_query_max_chars", "query.q"),
    ("GET", "/api/v1/laws?q=a&limit=3", None, "search_limit_max", "query.limit"),
    ("GET", "/admin/v1/ontology/concepts?q=abc", None, "concept_query_max_chars", "query.q"),
    ("GET", "/admin/v1/feedback?limit=3", None, "feedback_review_limit_max", "query.limit"),
    ("GET", "/admin/v1/audit-logs?from=2026-12-01&to=2026-12-01&limit=3", None, "audit_limit_max", "query.limit"),
    ("GET", "/admin/v1/audit-logs?from=2026-12-01&to=2026-12-03", None, "audit_range_max_days", "to: 기간은 2일까지"),
    ("GET", "/admin/v1/audit-logs/export?from=2026-12-01&to=2026-12-03", None, "audit_range_max_days", "to: 기간은 2일까지"),
    ("GET", "/admin/v1/ontology/candidates?limit=3", None, "concept_candidate_limit_max", "query.limit"),
    ("GET", "/admin/v1/ontology/requests/mine?limit=3", None, "concept_candidate_limit_max", "query.limit"),
    ("POST", "/admin/v1/ontology/concepts", {"concept_id": "C-1", "canonical_term": "가나다", "description": "가"},
     "concept_term_max_chars", "canonical_term"),
    ("POST", "/admin/v1/ontology/concepts", {"concept_id": "C-1", "canonical_term": "가", "description": "가나다"},
     "concept_description_max_chars", "description"),
    ("POST", "/admin/v1/ontology/concepts",
     {"concept_id": "C-1", "canonical_term": "가", "description": "가", "synonyms": ["나", "다", "라"]}, "concept_synonyms_max_items", "synonyms"),
]
OMITTED = [
    ("/admin/v1/feedback", "feedback_review_limit_default"), ("/admin/v1/ontology/candidates", "concept_candidate_limit_default"),
    ("/admin/v1/ontology/requests/mine", "concept_candidate_limit_default"),
    ("/admin/v1/audit-logs?from=2026-12-01&to=2026-12-01", "audit_limit_default"),
    (SEARCH, "search_limit_default"), (ARCHIVE, "archive_limit_default")]
SIZED = [(create_app, "max_body_bytes", 65536), (create_pipeline, "upload_max_bytes", 10485760)]


def test_every_request_limit_has_a_case_here():
    """새 칸을 더하면 아래 목록에도 더함. 내려받기 행 수만 `test_audit_logs.py` 가 봄."""
    cases = {case[3] for case in FOLLOWED} | {name for _, name in OMITTED} | {name for _, name, _ in SIZED}
    assert cases | {"audit_export_max_rows"} == set(type(LIMITS).model_fields)


@pytest.mark.parametrize(("method", "path", "body", "name", "field"), FOLLOWED)
def test_every_app_limit_follows_the_running_setting(app, method, path, body, name, field):
    """한도를 2 로 줄이면 재시작 없이 3 인 요청이 422(DB · 엔진에 닿기 전)."""
    app.state.settings_snapshot = limited(**{name: 2})
    app.state.pool = None
    res = request(app, method, path, **({"json": body} if body is not None else {}))
    assert res.status_code == 422 and field in res.json()["error"]["message"], res.text


@pytest.mark.parametrize(("path", "name"), OMITTED)
def test_omitted_page_size_follows_the_running_setting(app, monkeypatch, path, name):
    from rag_api.audit import view
    from rag_api.feedback import review
    from rag_api.ontology_requests import service as requests
    from rag_api.settings import ontology_candidates
    seen = []

    async def listed(*args, **_):
        seen.append(next(getattr(arg, "body", arg).limit for arg in args if hasattr(getattr(arg, "body", arg), "limit")))
        raise RuntimeError("여기까지만")
    for module, attr in ((review, "list_feedback"), (ontology_candidates, "list_candidates"), (requests, "mine"), (view, "list_logs"),
                         (public, "run_search")):
        monkeypatch.setattr(module, attr, listed)
    app.state.settings_snapshot, app.state.pool = limited(**{name: 4}), None
    app.state.archive = SimpleNamespace(search=listed)
    request(app, "POST" if path in (SEARCH, ARCHIVE) else "GET", path, **({"json": {"query": "가"}} if path in (SEARCH, ARCHIVE) else {}))
    assert seen == [4]


def test_ui_context_tells_the_screen_only_the_input_limits(app):
    app.state.settings_snapshot = limited(qa_question_max_chars=1000, upload_max_bytes=5)
    limits = request(app, "GET", "/api/v1/ui/context").json()["request_limits"]
    assert limits == {
        "search_query_max_chars": 200, "qa_question_max_chars": 1000, "feedback_comment_max_chars": 1000,
        "ojt_question_max_chars": 500, "ojt_dept_questions_max": 10, "ojt_public_questions_min": 3, "ojt_public_questions_max": 5,
        "reason_max_chars": 200, "document_query_max_chars": 100, "concept_query_max_chars": 100, "concept_term_max_chars": 128,
        "concept_synonyms_max_items": 50, "concept_description_max_chars": 2000, "upload_max_bytes": 5}


def test_ui_context_tells_the_screen_the_formats_but_not_the_conversion_limits(app):
    formats = DEFAULTS["upload_formats"].model_copy(update={"allowed": ("md", "pdf")})
    app.state.settings_snapshot = settings_snapshot(departments={"FIN": "재무"}, upload_formats=formats)
    assert request(app, "GET", "/api/v1/ui/context").json()["upload_formats"] == {"allowed": ["md", "pdf"]}


def test_swagger_shows_the_default_in_words_not_a_fixed_number(app):
    schemas = app.openapi()["components"]["schemas"]
    question = schemas["QARequest"]["properties"]["question"]
    assert "maxLength" not in question and question["description"] == "기본 500자, 회사 설정에 따라 다름"
    assert question["minLength"] == 1 and question["pattern"] == r"^[^\x00]*$"
    limit = schemas["SearchRequest"]["properties"]["limit"]
    assert not {"maximum", "default"} & limit.keys() and "10" in limit["description"] and "30" in limit["description"]
    assert "limit" not in schemas["SearchRequest"]["required"]


# --- 본문 크기: 실제 앱 두 개, 한도와 한도 + 1 바이트, 길이를 알린 요청과 청크 -------------------------------------------

UPLOAD = "/admin/v1/ingestion/uploads"
MULTIPART = "multipart/form-data; boundary=probe"
HEAD = (b'--probe\r\nContent-Disposition: form-data; name="mode"\r\n\r\nnew\r\n--probe\r\nContent-Disposition: form-data; '
        b'name="file"; filename="wrong.txt"\r\nContent-Type: text/plain\r\n\r\n')
TAIL = b"\r\n--probe--\r\n"


async def _pieces(data):
    half = len(data) // 2
    yield data[:half]
    yield data[half:]


def _send(app, path, size, chunked):
    """`size` 바이트 본문. 끊기지 않으면 두 앱 모두 내용이 틀려 422."""
    if path == UPLOAD:
        data, kind = HEAD + b"x" * (size - len(HEAD) - len(TAIL)) + TAIL, MULTIPART
    else:
        data, kind = b'{"query": ""}' + b" " * (size - 13), "application/json"
    assert len(data) == size
    return request(app, "POST", path, content=_pieces(data) if chunked else data, headers={"content-type": kind})


@pytest.mark.parametrize("chunked", [False, True], ids=["length", "chunked"])
@pytest.mark.parametrize(("make", "name", "default"), SIZED, ids=["app", "pipe"])
def test_body_limit_follows_the_running_setting_with_the_same_413(app, make, name, default, chunked):
    target, path = make(), SEARCH if make is create_app else UPLOAD
    target.dependency_overrides[get_auth_context] = app.dependency_overrides[get_auth_context]
    for snapshot, limit in ((None, default), (limited(**{name: default * 2}), default * 2), (limited(**{name: 20000}), 20000)):
        target.state.settings_snapshot = snapshot
        target.state.active_pack = "it_service"
        assert _send(target, path, limit, chunked).status_code == 422
        over = _send(target, path, limit + 1, chunked)
        assert over.status_code == 413
        if chunked:  # 받다가 끊음: 공통 오류. 길이를 알린 요청은 서버 기본 글
            assert over.json()["error"]["code"] == "VALIDATION_FAILED" and over.json()["error"]["trace_id"]
        else:
            assert over.text == "Content Too Large" and over.headers["content-type"].startswith("text/plain")


def test_only_the_upload_route_gets_the_upload_size(app):
    pipe = create_pipeline()
    pipe.state.settings_snapshot = limited(max_body_bytes=20000)
    for method, path in (("POST", UPLOAD + "/"), ("GET", UPLOAD), ("POST", "/internal/v1/settings/sync")):
        assert request(pipe, method, path, content=b"x" * 20001).status_code == 413, (method, path)
    assert request(pipe, "GET", "/healthz").status_code == 200


def test_answer_gets_every_running_setting(app, monkeypatch):
    """REST · MCP 공용 실행 경로가 이 요청이 고정한 판의 값을 답변 본체에 넘김."""
    from rag_api.qa import service
    seen = []

    async def answer(engine, llm, rules, settings, *_, **__):
        seen.append(settings)
        raise ApiError(503, "SERVICE_UNAVAILABLE", "여기까지만")
    monkeypatch.setattr(service, "answer", answer)
    app.state.engine = app.state.llm = app.state.rules = app.state.pool = None
    changed = parse_setting("qa_history", {"prompt_turns": 0, "include_assistant": False, "rewrite_mode": "off"})
    kinds, cycle = DEFAULTS["input_pii_policy"].block_types, DEFAULTS["document_review_cycle"]
    evidence, texts, tuning = DEFAULTS["answer_evidence"], DEFAULTS["answer_texts"], DEFAULTS["search_tuning"]
    expected = [service.QASettings({"FIN": "재무"}, QADepartments({"FIN": ("재무",)}, {}), kinds, 500, DEFAULTS["qa_history"], cycle, evidence, texts, tuning),
                service.QASettings({"FIN": "회계"}, QADepartments({"FIN": ("회계",)}, {}), (*kinds, "phone_number"), 900, changed,
                                   cycle.model_copy(update={"default_months": 3}), evidence.model_copy(update={"similarity_min": 0.55}),
                                   texts.model_copy(update={"insufficient": "근거 없음"}), tuning.model_copy(update={"min_ms": 700}))]
    for want in expected:
        app.state.settings_snapshot = settings_snapshot(
            departments=want.departments, qa_departments=want.qa_departments, qa_history=want.history,
            document_review_cycle=want.review_cycle, answer_evidence=want.evidence, answer_texts=want.texts, search_tuning=want.tuning,
            input_pii_policy=DEFAULTS["input_pii_policy"].model_copy(update={"block_types": want.pii_block}),
            request_limits=LIMITS.model_copy(update={"qa_question_max_chars": want.max_question_chars}))
        assert post(app, QA, {"question": "가" * want.max_question_chars}).status_code == 503
    assert seen == expected
