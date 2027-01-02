"""두 앱의 모든 주소가 호출 한도를 세는지 안 세는지. 새 주소를 만들면 여기 두 목록 가운데 하나에 적어야 함(호출 한도 정책: 여섯 기능만 세고, 관리 화면의 목록 · 상세와 업로드 진행은 뺌)."""
import asyncio
import re
from collections import Counter
from uuid import uuid4

from fastapi.routing import iter_route_contexts
from integration_common import keep_process_dictionary  # noqa: F401 (저절로 도는 fixture)
from test_company_roles import server_apps
from test_company_view_rules import UPLOAD, WORDS, file_of

from rag_shared.rate_accounting import Decision
from rag_shared.rate_limits import Subject

# 세는 주소 → (기능, 세는 자리까지 가는 요청)
COUNTED = {
    "POST /api/v1/search/documents": ("search", {"json": {"query": WORDS}}),
    "GET /api/v1/laws": ("search", {"params": {"q": "휴가"}}),
    "POST /api/v1/search/archive": ("archive", {"json": {"query": WORDS}}),
    "POST /api/v1/qa/answers": ("qa", {"json": {"question": WORDS}}),
    "POST /api/v1/feedback": ("feedback", {"json": {"feedback_type": "like", "question": WORDS}}),
    "GET /api/v1/documents/{doc_id}": ("document", {}),
    "GET /api/v1/documents/{doc_id}/compare": ("document", {"params": {"doc_version": "v1.0"}}),
    "GET /api/v1/laws/{law_id}": ("document", {}),
    "GET /admin/v1/documents/{doc_id}/versions/{version_id}/markdown": ("document", {}),
    "POST /api/v1/capture/text": ("qa", {"content": b"", "headers": {"content-type": "image/png"}}),
    f"GET {UPLOAD}/{{doc_id}}/versions/{{version_id}}/original": ("document", {}),
    f"POST {UPLOAD}": ("upload", {"data": {"mode": "new_version", "doc_id": "V-LGL-A"}, "files": {"file": ("a.md", file_of("V-LGL-A").encode())}}),
}
# 세지 않는 주소. 운영(상태 · 지표 · 두 앱 사이), 업로드 진행, 화면의 메뉴 · 추천 질문, 관리 화면(목록 · 상세 · 고치기)
NOT_COUNTED = """
GET /health
GET /healthz
GET /metrics
POST /internal/v1/settings/sync
GET /admin/v1/ingestion/uploads/{job_id}
GET /admin/v1/ingestion/uploads/{job_id}/events
GET /api/v1/ojt/questions
GET /api/v1/ui/context
GET /admin/v1/accounts
PUT /admin/v1/accounts/{user_id}/access-end-date
POST /admin/v1/accounts/{user_id}/deactivate
POST /admin/v1/accounts/{user_id}/dept-grants
POST /admin/v1/accounts/{user_id}/dept-grants/{grant_id}/revoke
PATCH /admin/v1/accounts/{user_id}/extra-depts
POST /admin/v1/accounts/{user_id}/reactivate
PUT /admin/v1/accounts/{user_id}/role
GET /admin/v1/audit-logs
GET /admin/v1/audit-logs/export
GET /admin/v1/conflicts
POST /admin/v1/conflicts
GET /admin/v1/conflicts/candidates
GET /admin/v1/conflicts/candidates/{task_id}
POST /admin/v1/conflicts/candidates/{task_id}/approve
POST /admin/v1/conflicts/candidates/{task_id}/reject
PATCH /admin/v1/conflicts/{conflict_id}
POST /admin/v1/conflicts/{conflict_id}/confirm
POST /admin/v1/conflicts/{conflict_id}/revoke
GET /admin/v1/departments
POST /admin/v1/departments
PATCH /admin/v1/departments/{dept_code}
PUT /admin/v1/departments/{dept_code}/ojt-questions
GET /admin/v1/documents
GET /admin/v1/documents/restore-jobs/{job_id}
GET /admin/v1/documents/{doc_id}
POST /admin/v1/documents/{doc_id}/abandon
PATCH /admin/v1/documents/{doc_id}/acl
POST /admin/v1/documents/{doc_id}/acl/rollback
PUT /admin/v1/documents/{doc_id}/discoverable
POST /admin/v1/documents/{doc_id}/expire
POST /admin/v1/documents/{doc_id}/extend
POST /admin/v1/documents/{doc_id}/reactivate
POST /admin/v1/documents/{doc_id}/rollback
POST /admin/v1/documents/{doc_id}/unpublish
POST /admin/v1/documents/{doc_id}/verify
POST /admin/v1/documents/{doc_id}/versions/{version_id}/approve
GET /admin/v1/documents/{doc_id}/versions/{version_id}/diff
POST /admin/v1/documents/{doc_id}/versions/{version_id}/reject
GET /admin/v1/feedback
GET /admin/v1/feedback/golden-candidates/export
GET /admin/v1/feedback/{feedback_id}
PATCH /admin/v1/feedback/{feedback_id}
PUT /admin/v1/ojt/public-questions
GET /admin/v1/ojt/questions
GET /admin/v1/ontology/candidates
GET /admin/v1/ontology/candidates/{task_id}
POST /admin/v1/ontology/candidates/{task_id}/approve
POST /admin/v1/ontology/candidates/{task_id}/reject
GET /admin/v1/ontology/concepts
POST /admin/v1/ontology/concepts
PATCH /admin/v1/ontology/concepts/{concept_id}
POST /admin/v1/ontology/concepts/{concept_id}/revoke
GET /admin/v1/ontology/relation-types
POST /admin/v1/ontology/relation-types
PATCH /admin/v1/ontology/relation-types/{relation_type}
GET /admin/v1/ontology/relations
POST /admin/v1/ontology/relations/{assertion_id}/restore
POST /admin/v1/ontology/relations/{assertion_id}/revoke
POST /admin/v1/ontology/requests
GET /admin/v1/ontology/requests/concepts
GET /admin/v1/ontology/requests/mine
GET /admin/v1/ontology/unregistered-terms
GET /admin/v1/packs
PUT /admin/v1/packs/active
POST /admin/v1/packs/reauth
GET /admin/v1/review-tasks
GET /admin/v1/review-tasks/{task_id}
POST /admin/v1/review-tasks/{task_id}/decision
GET /admin/v1/settings/policies
PUT /admin/v1/settings/policies/{key}
""".split("\n")[1:-1]


def routes_of(app) -> list[tuple[str, str]]:
    """명세에서 감춘 주소까지. Swagger 화면은 뺌."""
    return [(method, route.path) for route in iter_route_contexts(app.routes) if "HEAD" not in route.methods for method in sorted(route.methods)]


def test_every_address_is_known_to_be_counted_or_not(monkeypatch):
    async def run():
        seen = Counter()

        class Full:
            """한도를 다 쓴 사람: 세는 주소는 모두 429."""
            async def consume(self, feature, ctx, host):
                seen[feature] += 1
                return Decision(retry_at=2_000_000_000.0, retry_after=1), Subject("user", "manager", str(ctx.user_id))

            async def check_invalid_upload_context(self, ctx):
                pass

        async with server_apps(monkeypatch) as (_, client, intake):
            found = {}
            for ask in (client, intake):
                ask._transport.app.state.rate_limiter = Full()
                ask._transport.app.state.text_reader = object()  # 글자 읽기 서버가 있어야 캡처의 주소가 열림. 부르기 전에 막힘
                try:
                    for method, path in routes_of(ask._transport.app):
                        seen.clear()
                        _, sent = COUNTED.get(f"{method} {path}", (None, {} if method == "GET" else {"json": {}}))
                        r = await ask.request(method, re.sub(r"\{(\w+)[^}]*\}", lambda name: "V-HUB-D" if name[1] == "doc_id" else str(uuid4()), path), headers={"x-actor": "company_admin"} | sent.get("headers", {}),
                                              **{name: value for name, value in sent.items() if name != "headers"})
                        assert (r.status_code == 429) == bool(seen), (method, path, r.status_code)
                        found[f"{method} {path}"] = next(iter(seen), None)
                finally:
                    ask._transport.app.state.text_reader = None  # 앱이 끝날 때 닫지 않게
        assert {route: feature for route, feature in found.items() if feature} == {route: feature for route, (feature, _) in COUNTED.items()}
        assert sorted(route for route, feature in found.items() if feature is None) == sorted(NOT_COUNTED)  # 새 주소면 세는지 정해 위의 목록에
    asyncio.run(run())
