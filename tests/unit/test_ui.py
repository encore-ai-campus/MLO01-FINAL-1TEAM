from datetime import UTC, datetime

from fastapi import FastAPI
from fastapi.testclient import TestClient

from rag_api.adapters.rest import ui
from rag_api.auth.context import AuthContext, get_auth_context
from rag_api.contracts.common import ApiError, DiscoverableNotice, Status
from rag_api.contracts.documents import DocumentResponse
from rag_api.contracts.qa import Answered, InsufficientEvidence
from rag_api.contracts.search import SearchResponse
from rag_api.main import create_app

HTMX = {"HX-Request": "true"}


def make_client(*, signed_in=False):
    app = create_app()
    app.state.active_pack = "test"
    app.state.departments = {"HR": "인사팀"}
    if signed_in:
        app.dependency_overrides[get_auth_context] = lambda: AuthContext(
            principal_type="user", status="ACTIVE", dept_code="HR", active_pack="test",
            snapshot_at=datetime.now(UTC),
        )
    return TestClient(app)


def test_ui_pages_and_assets():
    client = make_client()
    assert 'hx-post="http://testserver/ui/search"' in client.get("/ui").text
    assert 'name="dept_filter"' in client.get("/ui").text
    assert 'id="login-form"' in client.get("/ui/demo").text
    assert client.get("/ui/static/js/htmx.min.js").is_success
    assert client.get("/ui/static/images/question-desk-favicon.png").is_success


def test_search_partial_displays_notice_with_no_matches(monkeypatch):
    async def search(body, request, ctx):
        assert body.include_benchmark and body.dept_filter == ["HR"]
        assert ctx.status == "ACTIVE"
        return SearchResponse(total=0, active_pack="test", documents=[], reference_templates=[],
                              term_cards=[], concepts=[], next_cursor="next", status=Status(), trace_id="test",
                              notices=[DiscoverableNotice(kind="discoverable", title="<문서>", dept_owner="HR",
                                                          dept_name="인사팀", text="협조전 제출")])

    monkeypatch.setattr(ui, "search_documents", search)
    client = make_client(signed_in=True)
    response = client.post("/ui/search", data={"query": "출장", "dept_filter": "HR", "include_benchmark": "true"}, headers=HTMX)
    assert response.is_success
    assert response.headers["X-Upmutok-Fragment"] == "true"
    assert "0건" in response.text and "협조전 제출" in response.text
    assert "&lt;문서&gt;" in response.text
    assert 'name="dept_filter" value="HR"' in response.text
    assert 'name="cursor" value="next"' in response.text
    fallback = client.post("/ui/search", data={"query": "출장", "dept_filter": "HR", "include_benchmark": "true"})
    assert 'id="ui-result"' in fallback.text and "협조전 제출" in fallback.text


def test_search_and_document_require_login():
    client = make_client()
    assert client.post("/ui/search", data={"query": "출장"}, headers=HTMX).status_code == 401
    assert client.get("/ui/documents/TRAVEL", headers=HTMX).status_code == 401


def test_qa_keeps_approval_gate():
    response = make_client().post("/ui/qa", data={"question": "출장"}, headers=HTMX)
    assert response.status_code == 401
    assert response.headers["X-Upmutok-Fragment"] == "true"
    assert "로그인이 필요" in response.text


def test_qa_renders_header_and_external_evidence(monkeypatch):
    async def active_user():
        return AuthContext(principal_type="user", status="ACTIVE", active_pack="test",
                           snapshot_at=datetime.now(UTC))

    async def answer(body, request, ctx):
        assert body.question == "양식" and body.doc_ids == ["FORM"]
        return Answered(
            header="외부 자료를 기준으로 안내합니다.", answer=[{"text": "해당 양식을 참고하세요.", "citations": ["c1"]}],
            evidence=[{"chunk_id": "c1", "doc_id": "FORM", "title": "양식", "dept_owner": "HR", "dept_name": "인사팀",
                       "section_path": "표준 양식", "clause_label": "표준 양식", "text": "양식 본문",
                       "source_tier": 2, "source_badge": None, "version_id": "1d78f4dc-51c0-4449-a786-bde813339735",
                       "version_tag": "v1", "effective_from": "2026-11-24", "version_badge": None}],
            conflict_clauses=[], notices=[], status=Status(), trace_id="test",
        )

    monkeypatch.setattr(ui, "qa_answers", answer)
    client = make_client()
    client.app.dependency_overrides[get_auth_context] = active_user
    response = client.post("/ui/qa", data={"question": "양식", "doc_ids": "FORM"}, headers=HTMX)
    assert response.is_success
    assert 'class="source-banner"' in response.text and "외부 자료 · 사내 규정 아님" in response.text
    assert 'href="#evidence-1"' in response.text and "chunk_id=c1" in response.text


def test_document_highlights_citation_as_text(monkeypatch):
    async def document(request, response, ctx, doc_id, version_tag, chunk_id):
        assert (doc_id, version_tag, chunk_id) == ("TRAVEL", "v1", "c1")
        return DocumentResponse(doc_id=doc_id, title="출장비 규정", doc_type="official_policy", source_tier=1,
                                dept_owner="HR", dept_name="인사팀", version_id="1d78f4dc-51c0-4449-a786-bde813339735",
                                version_tag="v1", effective_from="2026-11-24", effective_to=None, is_current=True,
                                version_badge=None, body="제3조 <증빙> 제출", versions=[], workflow=None, trace_id="test",
                                location={"chunk_id": chunk_id, "found": True, "section_path": "제3조", "text": "<증빙>"})

    monkeypatch.setattr(ui, "get_document", document)
    response = make_client(signed_in=True).get("/ui/documents/TRAVEL?doc_version=v1&chunk_id=c1", headers=HTMX)
    assert response.is_success
    assert '<mark id="ui-citation" tabindex="-1">&lt;증빙&gt;</mark>' in response.text


def test_document_access_denial_displays_cooperation_guide(monkeypatch):
    async def document(*args):
        raise ApiError(403, "ACL_DENIED", "열람 권한이 없는 문서입니다.",
                       {"dept_name": "인사팀", "text": "협조전을 제출해 주세요."})

    monkeypatch.setattr(ui, "get_document", document)
    response = make_client(signed_in=True).get("/ui/documents/TRAVEL", headers=HTMX)
    assert response.status_code == 403
    assert "인사팀" in response.text and "협조전을 제출해 주세요." in response.text


def test_qa_shows_suggestions_and_ignores_empty_document_selection(monkeypatch):
    async def answer(body, request, ctx):
        assert body.doc_ids == []
        return InsufficientEvidence(
            message="근거가 부족합니다.", notices=[], suggested_questions=["연차는 어떻게 신청하나요?"],
            status=Status(), trace_id="test",
        )

    monkeypatch.setattr(ui, "qa_answers", answer)
    response = make_client(signed_in=True).post("/ui/qa", data={"question": "연차", "doc_ids": ""})
    assert response.is_success
    assert 'data-qa-suggestion="연차는 어떻게 신청하나요?"' in response.text
    assert 'name="question" maxlength="500" value="연차"' in response.text


def test_main_screen_uses_registered_session_routes():
    client = make_client()

    @client.app.get("/login", name="page")
    def login_page():
        return {}

    @client.app.get("/api/v1/auth/me", name="me")
    def auth_me():
        return {}

    @client.app.post("/api/v1/auth/logout", name="logout", status_code=204)
    def auth_logout():
        return None

    home = client.get("/ui")
    assert 'data-me="/api/v1/auth/me"' in home.text
    assert 'data-logout="/api/v1/auth/logout"' in home.text
    denied = client.post("/ui/qa", data={"question": "연차"}, headers=HTMX)
    assert denied.status_code == 204 and denied.headers["HX-Redirect"] == "/login"
    direct = client.get("/ui/documents/TRAVEL", follow_redirects=False)
    assert direct.status_code == 303 and direct.headers["location"] == "/login"


    def expired_session():
        raise ApiError(401, "UNAUTHENTICATED", "세션이 만료됐습니다.")

    client.app.dependency_overrides[get_auth_context] = expired_session
    expired = client.get("/ui", follow_redirects=False)
    assert expired.status_code == 303 and expired.headers["location"] == "/login"


def test_root_redirects_to_existing_main_screen():
    response = make_client().get("/", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/ui"
    assert response.headers["cache-control"] == "no-store"


def test_mount_ui_preserves_a_registered_root_page():
    app = FastAPI()

    @app.get("/")
    def existing_root():
        return {"page": "existing"}

    ui.mount_ui(app)
    client = TestClient(app)
    assert client.get("/").json() == {"page": "existing"}
    assert sum(getattr(route, "path", None) == "/" for route in app.routes) == 1
