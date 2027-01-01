"""Swagger(OpenAPI)가 명세와 같은지: 경로마다 명세의 상태 코드 · 오류 코드가 응답 문서에 있는지, 그리고 응답 검사기(openapi_check)가
어긋남을 실제로 잡는지. 실제 응답이 문서와 맞는지는 단위 · 통합 시험의 요청 도우미가 모든 응답에 검사함(asgi_client · 통합 conftest)."""
import json
import uuid

import pytest
from asgi_client import post
from fakes import settings_snapshot
from openapi_check import SPEC, errors, problems, sse_items

from rag_api.contracts.search import DocumentHit
from rag_api.main import create_app as create_api_app
from rag_pipeline.ingestion import Job, JobView
from rag_pipeline.main import create_app as create_pipeline_app

pytestmark = pytest.mark.usefixtures("open_accounts")

UPLOADS = "/admin/v1/ingestion/uploads"
ADMIN_DOCS = "/admin/v1/documents"
CONCEPTS = "/admin/v1/ontology/concepts"
CANDIDATES = "/admin/v1/ontology/candidates"
RELATIONS, RELATION_TYPES, CONFLICTS = "/admin/v1/ontology/relations", "/admin/v1/ontology/relation-types", "/admin/v1/conflicts"
REQUESTS = "/admin/v1/ontology/requests"
# 명세(docs/api/*.md)의 상태 코드 → 그 코드의 오류 코드(설명에 있어야 함). 공통 오류는 api/common.md 4.2 · 4.3
COMMON = {401: ["UNAUTHENTICATED"], 429: ["RATE_LIMITED"], 500: ["INTERNAL_ERROR"], 503: ["SERVICE_UNAVAILABLE"]}
ADMIN_COMMON = {
    401: ["UNAUTHENTICATED"],
    403: ["ACCOUNT_PENDING", "ACCOUNT_REJECTED", "ACCOUNT_INACTIVE", "ROLE_REQUIRED"],
    422: ["VALIDATION_FAILED"],
    500: ["INTERNAL_ERROR"],
    503: ["SERVICE_UNAVAILABLE"],
}
CODES = {
    ("POST", "/api/v1/search/documents"): {200: [], 413: [], 422: ["VALIDATION_FAILED"], **COMMON},
    ("POST", "/api/v1/search/archive"): {200: [], 403: ["ACCOUNT_PENDING", "ACCOUNT_REJECTED"],
                                      413: [], 422: ["VALIDATION_FAILED"], **COMMON},
    ("POST", "/api/v1/qa/answers"): {200: [], 403: ["ACCOUNT_PENDING", "ACCOUNT_REJECTED", "ACCOUNT_INACTIVE"], 413: [],
                                     422: ["VALIDATION_FAILED"], **COMMON},
    ("GET", "/api/v1/ojt/questions"): {200: [], 401: ["UNAUTHENTICATED"], 403: ["ACCOUNT_INACTIVE"],
                                       500: ["INTERNAL_ERROR"], 503: ["SERVICE_UNAVAILABLE"]},
    ("POST", "/api/v1/feedback"): {201: [], 400: ["VALIDATION_FAILED"], 403: ["ACCOUNT_PENDING", "ACCOUNT_REJECTED"],
                                 413: [], 422: ["VALIDATION_FAILED"], **COMMON},
    ("GET", "/api/v1/documents/{doc_id}"): {200: [], 403: ["ACL_DENIED"], 404: ["NOT_FOUND"], 422: ["VALIDATION_FAILED"], **COMMON},
    ("GET", "/api/v1/documents/{doc_id}/compare"): {200: [], 403: ["ACL_DENIED"], 404: ["NOT_FOUND"], 422: ["VALIDATION_FAILED"], **COMMON},
    ("GET", "/admin/v1/feedback"): {200: [], 401: ["UNAUTHENTICATED"],
                                    403: ["ACCOUNT_PENDING", "ACCOUNT_REJECTED", "ROLE_REQUIRED"],
                                    422: ["VALIDATION_FAILED"], 500: ["INTERNAL_ERROR"], 503: ["SERVICE_UNAVAILABLE"]},
    ("GET", "/admin/v1/feedback/golden-candidates/export"): {200: [], **ADMIN_COMMON},
    ("GET", "/admin/v1/feedback/{feedback_id}"): {200: [], 404: ["NOT_FOUND"], **ADMIN_COMMON},
    ("PATCH", "/admin/v1/feedback/{feedback_id}"): {
        200: [], 400: ["VALIDATION_FAILED"], 404: ["NOT_FOUND"], 409: ["CONFLICT"], 413: [], **ADMIN_COMMON},
    ("GET", "/admin/v1/ojt/questions"): {200: [], 401: ["UNAUTHENTICATED"],
                                         403: ["ACCOUNT_PENDING", "ACCOUNT_REJECTED", "ACCOUNT_INACTIVE", "ROLE_REQUIRED"],
                                         500: ["INTERNAL_ERROR"], 503: ["SERVICE_UNAVAILABLE"]},
    ("PUT", "/admin/v1/departments/{dept_code}/ojt-questions"): {
        200: [], 404: ["NOT_FOUND"], 413: [], **ADMIN_COMMON},
    ("PUT", "/admin/v1/ojt/public-questions"): {
        200: [], 413: [], **ADMIN_COMMON},
    ("GET", "/admin/v1/review-tasks"): {200: [], 401: ["UNAUTHENTICATED"],
                                        403: ["ACCOUNT_PENDING", "ACCOUNT_REJECTED", "ACCOUNT_INACTIVE", "ROLE_REQUIRED"],
                                        500: ["INTERNAL_ERROR"], 503: ["SERVICE_UNAVAILABLE"]},
    ("GET", "/admin/v1/packs"): {200: [], 401: ["UNAUTHENTICATED"],
                                 403: ["ACCOUNT_PENDING", "ACCOUNT_REJECTED", "ACCOUNT_INACTIVE", "ROLE_REQUIRED"],
                                 500: ["INTERNAL_ERROR"], 503: ["SERVICE_UNAVAILABLE"]},
    ("PUT", "/admin/v1/packs/active"): {
        200: [], 400: ["VALIDATION_FAILED"], 409: ["CONFLICT"], 413: [], **ADMIN_COMMON,
        403: [*ADMIN_COMMON[403], "REAUTH_REQUIRED"]},
    ("GET", "/admin/v1/settings/policies"): {200: [], 401: ["UNAUTHENTICATED"],
                                            403: ["ACCOUNT_PENDING", "ACCOUNT_REJECTED", "ACCOUNT_INACTIVE", "ROLE_REQUIRED"],
                                            500: ["INTERNAL_ERROR"], 503: ["SERVICE_UNAVAILABLE"]},
    ("PUT", "/admin/v1/settings/policies/{key}"): {
        200: [], 400: ["VALIDATION_FAILED"], 404: ["NOT_FOUND"], 409: ["CONFLICT", "VERSION_MISMATCH"], 413: [], **ADMIN_COMMON},
    ("GET", ADMIN_DOCS):{200: [], **ADMIN_COMMON},
    ("GET", ADMIN_DOCS + "/restore-jobs/{job_id}"): {200: [], 404: ["NOT_FOUND"], **ADMIN_COMMON},
    ("GET", ADMIN_DOCS + "/{doc_id}"): {200: [], 404: ["NOT_FOUND"], **ADMIN_COMMON},
    ("GET", ADMIN_DOCS + "/{doc_id}/versions/{version_id}/diff"): {
        200: [], 404: ["NOT_FOUND"], 409: ["REVIEW_VERSION_CHANGED"], **ADMIN_COMMON},
    ("GET", ADMIN_DOCS + "/{doc_id}/versions/{version_id}/markdown"): {
        200: [], 404: ["NOT_FOUND"], 409: ["REVIEW_VERSION_CHANGED"], 429: ["RATE_LIMITED"], **ADMIN_COMMON},
    ("POST", ADMIN_DOCS + "/{doc_id}/versions/{version_id}/approve"): {
        202: [], 400: ["VALIDATION_FAILED"], 404: ["NOT_FOUND"],
        409: ["REVIEW_VERSION_CHANGED", "CONFLICT"], 413: [], **ADMIN_COMMON},
    ("POST", ADMIN_DOCS + "/{doc_id}/versions/{version_id}/reject"): {
        200: [], 400: ["VALIDATION_FAILED"], 404: ["NOT_FOUND"], 409: ["REVIEW_VERSION_CHANGED"], 413: [], **ADMIN_COMMON},
    ("POST", ADMIN_DOCS + "/{doc_id}/abandon"): {
        200: [], 400: ["VALIDATION_FAILED"], 404: ["NOT_FOUND"], 409: ["CONFLICT"], 413: [], **ADMIN_COMMON},
    ("POST", ADMIN_DOCS + "/{doc_id}/unpublish"): {
        200: [], 400: ["VALIDATION_FAILED"], 404: ["NOT_FOUND"], 409: ["CONFLICT"], 413: [], **ADMIN_COMMON},
    ("POST", ADMIN_DOCS + "/{doc_id}/extend"): {
        200: [], 400: ["VALIDATION_FAILED"], 404: ["NOT_FOUND"], 409: ["CONFLICT"], 413: [], **ADMIN_COMMON},
    ("POST", ADMIN_DOCS + "/{doc_id}/expire"): {
        200: [], 400: ["VALIDATION_FAILED"], 404: ["NOT_FOUND"], 409: ["CONFLICT"], 413: [], **ADMIN_COMMON},
    ("POST", ADMIN_DOCS + "/{doc_id}/verify"): {
        200: [], 404: ["NOT_FOUND"], 409: ["CONFLICT"], **ADMIN_COMMON},
    ("POST", ADMIN_DOCS + "/{doc_id}/rollback"): {
        202: [], 400: ["VALIDATION_FAILED"], 404: ["NOT_FOUND"], 409: ["CONFLICT"], 413: [], **ADMIN_COMMON},
    ("POST", ADMIN_DOCS + "/{doc_id}/reactivate"): {
        202: [], 400: ["VALIDATION_FAILED"], 404: ["NOT_FOUND"], 409: ["CONFLICT"], 413: [], **ADMIN_COMMON},
    ("PATCH", ADMIN_DOCS + "/{doc_id}/acl"): {
        200: [], 400: ["VALIDATION_FAILED"], 404: ["NOT_FOUND"], 413: [], **ADMIN_COMMON},
    ("POST", ADMIN_DOCS + "/{doc_id}/acl/rollback"): {
        200: [], 400: ["VALIDATION_FAILED"], 404: ["NOT_FOUND"], 409: ["CONFLICT"], 413: [], **ADMIN_COMMON},
    ("PUT", ADMIN_DOCS + "/{doc_id}/discoverable"): {
        200: [], 404: ["NOT_FOUND"], 409: ["CONFLICT"], 413: [], **ADMIN_COMMON},
    ("GET", "/admin/v1/audit-logs"): {200: [], **ADMIN_COMMON},
    ("GET", "/admin/v1/audit-logs/export"): {200: [], **ADMIN_COMMON},
    ("GET", CONCEPTS): {200: [], **ADMIN_COMMON},
    ("POST", CONCEPTS): {201: [], 400: ["VALIDATION_FAILED"], 409: ["CONFLICT", "CONCEPT_EXISTS", "TERM_CONFLICT"], 413: [],
                         **ADMIN_COMMON},
    ("PATCH", CONCEPTS + "/{concept_id}"): {200: [], 400: ["VALIDATION_FAILED"], 404: ["NOT_FOUND"],
                                            409: ["CONFLICT", "TERM_CONFLICT", "CONCEPT_REVOKED"], 413: [], **ADMIN_COMMON},
    ("POST", CONCEPTS + "/{concept_id}/revoke"): {200: [], 400: ["VALIDATION_FAILED"], 404: ["NOT_FOUND"],
                                                  409: ["CONFLICT", "CONCEPT_REVOKED"], 413: [], **ADMIN_COMMON},
    ("GET", "/admin/v1/accounts"): {200: [], **ADMIN_COMMON},
    ("PUT", "/admin/v1/accounts/{user_id}/role"): {200: [], 400: ["VALIDATION_FAILED"], 404: ["NOT_FOUND"],
                                                   409: ["CONFLICT", "OWN_ROLE", "LAST_HOLDER", "HAS_END_DATE", "HAS_EXTRA_DEPTS", "HAS_DEPT_GRANTS"], 413: [], **ADMIN_COMMON},
    ("PUT", "/admin/v1/accounts/{user_id}/access-end-date"): {200: [], 400: ["VALIDATION_FAILED"], 404: ["NOT_FOUND"], 409: ["CONFLICT", "OWN_ACCOUNT", "LAST_HOLDER"],
                                                              413: [], **ADMIN_COMMON},
    ("POST", "/admin/v1/accounts/{user_id}/deactivate"): {200: [], 400: ["VALIDATION_FAILED"], 404: ["NOT_FOUND"], 409: ["CONFLICT", "OWN_ACCOUNT", "LAST_HOLDER"], 413: [], **ADMIN_COMMON},
    ("POST", "/admin/v1/accounts/{user_id}/reactivate"): {200: [], 400: ["VALIDATION_FAILED"], 404: ["NOT_FOUND"], 413: [], **ADMIN_COMMON},
    ("PATCH", "/admin/v1/accounts/{user_id}/extra-depts"): {200: [], 400: ["VALIDATION_FAILED"], 404: ["NOT_FOUND"], 409: ["CONFLICT", "OWN_ACCOUNT", "SYSTEM_ADMIN", "ACCOUNT_EXPIRED"], 413: [], **ADMIN_COMMON},
    ("POST", "/admin/v1/accounts/{user_id}/dept-grants"): {200: [], 400: ["VALIDATION_FAILED"], 404: ["NOT_FOUND"],
                                                          409: ["CONFLICT", "OWN_ACCOUNT", "SYSTEM_ADMIN", "ALREADY_OPEN"], 413: [], **ADMIN_COMMON},
    ("POST", "/admin/v1/accounts/{user_id}/dept-grants/{grant_id}/revoke"): {200: [], 400: ["VALIDATION_FAILED"], 404: ["NOT_FOUND"], 409: ["CONFLICT", "OWN_ACCOUNT"], 413: [], **ADMIN_COMMON},
    ("GET", RELATIONS): {200: [], **ADMIN_COMMON},
    ("GET", "/admin/v1/departments"): {200: [], **ADMIN_COMMON},
    ("POST", "/admin/v1/departments"): {201: [], 400: ["VALIDATION_FAILED"], 409: ["CONFLICT"], 413: [], **ADMIN_COMMON},
    ("PATCH", "/admin/v1/departments/{dept_code}"): {200: [], 400: ["VALIDATION_FAILED"], 404: ["NOT_FOUND"], 409: ["CONFLICT"], 413: [], **ADMIN_COMMON},
    ("GET", "/admin/v1/review-tasks/{task_id}"): {200: [], 404: ["NOT_FOUND"], 409: ["CONFLICT"], **ADMIN_COMMON},
    ("POST", "/admin/v1/review-tasks/{task_id}/decision"): {200: [], 400: ["VALIDATION_FAILED"], 404: ["NOT_FOUND"], 409: ["CONFLICT"], 413: [], **ADMIN_COMMON},
    ("GET", "/admin/v1/ontology/unregistered-terms"): {200: [], **ADMIN_COMMON},
    ("GET", RELATION_TYPES): {200: [], **ADMIN_COMMON},
    ("POST", RELATION_TYPES): {201: [], 400: ["VALIDATION_FAILED"], 409: ["CONFLICT"], 413: [], **ADMIN_COMMON},
    ("PATCH", RELATION_TYPES + "/{relation_type}"): {200: [], 400: ["VALIDATION_FAILED"], 404: ["NOT_FOUND"], 409: ["CONFLICT"], 413: [], **ADMIN_COMMON},
    **{("POST", f"{path}/{action}"): {200: [], 400: ["VALIDATION_FAILED"], 404: ["NOT_FOUND"], 409: ["CONFLICT"], 413: [], **ADMIN_COMMON}
       for path, actions in ((RELATIONS + "/{assertion_id}", ("revoke", "restore")), (CONFLICTS + "/{conflict_id}", ("confirm", "revoke")),
                             (CONFLICTS + "/candidates/{task_id}", ("approve", "reject"))) for action in actions},
    ("GET", CONFLICTS): {200: [], **ADMIN_COMMON},
    ("POST", CONFLICTS): {201: [], 400: ["VALIDATION_FAILED"], 409: ["CONFLICT"], 413: [], **ADMIN_COMMON},
    ("PATCH", CONFLICTS + "/{conflict_id}"): {200: [], 400: ["VALIDATION_FAILED"], 404: ["NOT_FOUND"], 409: ["CONFLICT"], 413: [], **ADMIN_COMMON},
    ("GET", CONFLICTS + "/candidates"): {200: [], **ADMIN_COMMON},
    ("GET", CONFLICTS + "/candidates/{task_id}"): {200: [], 404: ["NOT_FOUND"], **ADMIN_COMMON},
    ("GET", CANDIDATES): {200: [], **ADMIN_COMMON},
    ("GET", CANDIDATES + "/{task_id}"): {200: [], 404: ["NOT_FOUND"], **ADMIN_COMMON},
    ("POST", CANDIDATES + "/{task_id}/approve"): {
        200: [], 400: ["VALIDATION_FAILED"], 404: ["NOT_FOUND"], 413: [], **ADMIN_COMMON,
        409: ["CONFLICT", "CANDIDATE_DECIDED", "CONCEPT_CHANGED", "SOURCE_UNAVAILABLE", "SOURCE_ACCESS_CHANGED", "CANDIDATE_INVALID"]},
    ("POST", CANDIDATES + "/{task_id}/reject"): {
        200: [], 400: ["VALIDATION_FAILED"], 404: ["NOT_FOUND"], 409: ["CONFLICT", "CANDIDATE_DECIDED"], 413: [], **ADMIN_COMMON},
    ("POST", REQUESTS): {201: [], 400: ["VALIDATION_FAILED"], 404: ["NOT_FOUND"], 409: ["CONFLICT", "REQUEST_PENDING"], 413: [],
                         **ADMIN_COMMON},
    ("GET", REQUESTS + "/mine"): {200: [], 404: ["NOT_FOUND"], **ADMIN_COMMON},
    ("GET", REQUESTS + "/concepts"): {200: [], 404: ["NOT_FOUND"], **ADMIN_COMMON},
    ("GET", "/api/v1/laws"): {200: [], 403: ["ACCOUNT_PENDING", "ACCOUNT_REJECTED", "ACCOUNT_INACTIVE"], 422: ["VALIDATION_FAILED"], **COMMON},
    ("GET", "/api/v1/laws/{law_id}"): {200: [], 403: ["ACCOUNT_PENDING", "ACCOUNT_REJECTED", "ACCOUNT_INACTIVE"], 404: ["NOT_FOUND"],
                                       422: ["VALIDATION_FAILED"], **COMMON},
    ("POST", "/api/v1/capture/text"): {200: [], 403: ["ACCOUNT_PENDING", "ACCOUNT_REJECTED", "ACCOUNT_INACTIVE"], 404: ["NOT_FOUND"], 413: [],
                                       422: ["VALIDATION_FAILED"], **COMMON},
    ("POST", UPLOADS): {202: [], 400: ["VALIDATION_FAILED"], 401: ["UNAUTHENTICATED"],
                        403: ["ROLE_REQUIRED", "ACCOUNT_PENDING", "ACCOUNT_REJECTED"], 404: ["NOT_FOUND"], 409: ["CONFLICT"], 413: [],
                        422: ["VALIDATION_FAILED"], 429: ["RATE_LIMITED"], 500: ["INTERNAL_ERROR"], 503: ["SERVICE_UNAVAILABLE"]},
    ("GET", UPLOADS + "/{job_id}"): {200: [], 401: ["UNAUTHENTICATED"], 404: ["NOT_FOUND"], 500: ["INTERNAL_ERROR"],
                                     503: ["SERVICE_UNAVAILABLE"]},
    ("GET", UPLOADS + "/{job_id}/events"): {200: [], 401: ["UNAUTHENTICATED"], 404: ["NOT_FOUND"], 500: ["INTERNAL_ERROR"],
                                            503: ["SERVICE_UNAVAILABLE"]},
    ("GET", UPLOADS + "/{doc_id}/versions/{version_id}/original"): {
        200: [], 404: ["NOT_FOUND"], 409: ["REVIEW_VERSION_CHANGED"], 429: ["RATE_LIMITED"], **ADMIN_COMMON},
}
API, PIPELINE = create_api_app().openapi(), create_pipeline_app().openapi()


def spec_of(path: str) -> dict:
    return PIPELINE if path.startswith(UPLOADS) else API


def test_the_table_covers_every_route_in_the_api_list():
    assert set(CODES) == set().union(*SPEC.values())


@pytest.mark.parametrize("route", sorted(CODES))
def test_spec_status_and_error_codes_are_in_openapi(route):
    method, path = route
    responses = spec_of(path)["paths"][path][method.lower()]["responses"]
    for status, codes in CODES[route].items():
        assert str(status) in responses, f"{method} {path}: {status} 없음"
        missing = [c for c in codes if c not in responses[str(status)]["description"]]
        assert not missing, f"{method} {path} {status}: 설명에 {missing} 없음"
    if route == ("POST", UPLOADS):
        description = responses["503"]["description"]
        assert "원본 저장에 실패" in description
        assert "일시 오류 재시도 후에도 PostgreSQL 접수 확정을 확인하지 못했습니다" in description
        assert "마지막 커밋 응답이 유실된 경우 실제 접수가 기록되어 있을 수 있습니다" in description
        assert "호출 한도를 확인하지 못한 경우" in description


@pytest.mark.parametrize("route", sorted(CODES))
def test_a_closed_account_is_documented_on_every_route(route):
    """막는 자리가 하나라(`account_state.refuse_closed`) 비로그인도 쓰는 경로까지 모두 낼 수 있음."""
    method, path = route
    responses = spec_of(path)["paths"][path][method.lower()]["responses"]
    assert "ACCOUNT_INACTIVE" in responses["403"]["description"] and "ACCOUNT_EXPIRED" in responses["403"]["description"] and "503" in responses


@pytest.mark.parametrize("route", sorted(CODES))
def test_error_bodies_are_the_common_error_shape(route):
    """JSON 오류 응답은 모두 `{"error": {code, message, trace_id, …}}`(api/common.md 4.2). 422 의 FastAPI 기본(detail)은 남지 않음."""
    method, path = route
    spec = spec_of(path)
    for status, doc in spec["paths"][path][method.lower()]["responses"].items():
        if int(status) >= 400:
            body = {"error": {"code": "X", "message": "m", "trace_id": "t"}}
            if route == ("POST", "/api/v1/feedback") and status == "400":
                body["error"] |= {"field": "question", "issues": ["DATA:PII_IN_REASON:card_number"]}
            if "ACL_DENIED" in doc["description"]:
                body["error"] |= {"dept_owner": "HR", "dept_name": "인사", "text": "협조전"}
            assert not errors(doc["content"]["application/json"]["schema"], body, spec), (route, status)
            assert errors(doc["content"]["application/json"]["schema"], {"detail": []}, spec), (route, status)


def test_sse_route_documents_status_events_with_the_job_view_body():
    assert PIPELINE["openapi"] == "3.1.0"
    media = PIPELINE["paths"][UPLOADS + "/{job_id}/events"]["get"]["responses"]["200"]["content"]["text/event-stream"]
    assert media["schema"] == {"type": "string"} and "itemSchema" not in media
    doc = media["x-sse-event-schema"]
    assert doc["properties"]["event"]["const"] == "status"
    assert doc["properties"]["data"]["contentSchema"] == {"$ref": "#/components/schemas/JobView"}


def test_pack_routes_schema_matches_contract():
    assert set(API["paths"]["/admin/v1/packs"]) == {"get"}
    responses = API["paths"]["/admin/v1/packs"]["get"]["responses"]
    assert set(responses) == {"200", "401", "403", "500", "503"}
    assert responses["200"]["headers"]["Cache-Control"]["schema"] == {"type": "string", "const": "private, no-store"}
    schema = responses["200"]["content"]["application/json"]["schema"]
    valid_list = {
        "active_pack": "it_service",
        "available_packs": [],
        "status": "synced",
        "sync_details": {"app": "synced", "pipe": "synced"},
        "trace_id": "adm-1",
    }
    assert not errors(schema, valid_list, API)
    assert not errors(schema, {**valid_list, "status": "partial_sync", "sync_details": {"app": "synced", "pipe": "unreachable"}}, API)
    assert errors(schema, {**valid_list, "available_packs": [1]}, API)
    assert errors(schema, {**valid_list, "status": "other"}, API)
    assert errors(schema, {"active_pack": "it_service", "available_packs": [], "trace_id": "adm-1"}, API)

    assert set(API["paths"]["/admin/v1/packs/active"]) == {"put"}
    switch_res = API["paths"]["/admin/v1/packs/active"]["put"]["responses"]
    assert set(switch_res) == {"200", "400", "401", "403", "409", "413", "422", "500", "503"}
    assert switch_res["200"]["headers"]["Cache-Control"]["schema"] == {"type": "string", "const": "private, no-store"}
    switch_schema = switch_res["200"]["content"]["application/json"]["schema"]
    assert not errors(switch_schema, {**valid_list, "warnings": ["WARN:PII_IN_REASON"]}, API)
    assert errors(switch_schema, {**valid_list, "warnings": [1]}, API)

    assert "/internal/v1/settings/sync" not in PIPELINE["paths"]
    assert "SyncRequest" not in PIPELINE["components"]["schemas"]


def test_ojt_questions_schema_matches_contract():
    assert set(API["paths"]["/api/v1/ojt/questions"]) == {"get"}
    responses = API["paths"]["/api/v1/ojt/questions"]["get"]["responses"]
    assert set(responses) == {"200", "401", "403", "500", "503"}
    assert responses["200"]["headers"]["Cache-Control"]["schema"] == {"type": "string", "const": "private, no-store"}
    schema = responses["200"]["content"]["application/json"]["schema"]
    assert not errors(schema, {"audience": "department", "dept_code": "FIN", "questions": ["질문"], "trace_id": "ojt-1"}, API)
    assert not errors(schema, {"audience": "public", "dept_code": None, "questions": [], "trace_id": "ojt-1"}, API)
    assert errors(schema, {"audience": "other", "dept_code": None, "questions": [], "trace_id": "ojt-1"}, API)
    assert errors(schema, {"audience": "department", "dept_code": "FIN", "questions": [1], "trace_id": "ojt-1"}, API)

    for path, expected_codes in (
        ("/admin/v1/departments/{dept_code}/ojt-questions", {"200", "401", "403", "404", "413", "422", "500", "503"}),
        ("/admin/v1/ojt/public-questions", {"200", "401", "403", "413", "422", "500", "503"}),
    ):
        assert set(API["paths"][path]) == {"put"}
        put_res = API["paths"][path]["put"]["responses"]
        assert set(put_res) == expected_codes
        assert put_res["200"]["headers"]["Cache-Control"]["schema"] == {"type": "string", "const": "private, no-store"}


def test_managed_ojt_questions_schema_matches_contract():
    assert set(API["paths"]["/admin/v1/ojt/questions"]) == {"get"}
    responses = API["paths"]["/admin/v1/ojt/questions"]["get"]["responses"]
    assert set(responses) == {"200", "401", "403", "500", "503"}
    assert responses["200"]["headers"]["Cache-Control"]["schema"] == {"type": "string", "const": "private, no-store"}
    schema = responses["200"]["content"]["application/json"]["schema"]
    departments = [{"dept_code": "HR", "questions": ["질문"]}]
    assert not errors(schema, {"public": ["질문"], "departments": departments, "trace_id": "adm-1"}, API)
    assert not errors(schema, {"public": None, "departments": [], "trace_id": "adm-1"}, API)
    assert errors(schema, {"departments": departments, "trace_id": "adm-1"}, API)


def test_documents_admin_routes_declare_private_no_store_and_warnings():
    admin_routes = [route for route in CODES if route[1].startswith(ADMIN_DOCS)]
    assert len(admin_routes) == 17
    for method, path in admin_routes:
        responses = API["paths"][path][method.lower()]["responses"]
        ok_status = "202" if "202" in responses else "200"
        assert responses[ok_status]["headers"]["Cache-Control"]["schema"] == {"type": "string", "const": "private, no-store"}
    schemas = API["components"]["schemas"]
    for model in ("AdminDocumentResponse", "AdminDocumentAclResponse", "RestoreJobAcceptedResponse"):
        warnings = schemas[model]["properties"]["warnings"]
        assert (warnings["type"], warnings["items"]["type"]) == ("array", "string")
    assert "audit_log_id" in schemas["AdminDocumentAclResponse"]["properties"]
    assert schemas["AdminDocumentDetailResponse"]["properties"]["restore_job"]
    assert schemas["RestoreJobStatusResponse"]["properties"]["state"]
    pending_props = schemas["PendingVersionSummary"]["properties"]
    assert pending_props["can_approve"]["type"] == "boolean"
    assert pending_props["can_reject"]["type"] == "boolean"
    pending_reason_enum = next(s["enum"] for s in pending_props["review_reason"]["anyOf"] if "enum" in s)
    doc_reason_enum = next(s["enum"] for s in schemas["AdminDocument"]["properties"]["review_reason"]["anyOf"] if "enum" in s)
    assert schemas["AdminDocument"]["properties"]["allowed_actions"]["items"]["enum"] == [
        "browse", "view_rejections", "abandon", "unpublish", "extend", "expire", "verify", "set_discoverable", "rollback", "reactivate", "update_acl", "change_owner"]
    assert "manual_review" in pending_reason_enum and "manual_review" in doc_reason_enum


def test_ui_context_returns_200_with_workflow_capabilities():
    from datetime import UTC, datetime
    from uuid import UUID

    from fastapi.testclient import TestClient

    from rag_api.auth.context import AuthContext
    from rag_api.main import create_app

    async def active_newhire(_request):
        return AuthContext(
            principal_type="user",
            user_id=UUID("00000000-0000-4000-8000-000000000011"),
            status="ACTIVE",
            dept_code="ENG",
            role="NEW_HIRE",
            active_pack="it_service",
            snapshot_at=datetime.now(UTC),
        )

    app = create_app(auth_resolver=active_newhire)
    app.state.settings_snapshot = settings_snapshot(departments={"ENG": "개발", "HR": "인사"})
    client = TestClient(app)
    res = client.get("/api/v1/ui/context")
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["authenticated"] is True and body["account_dept"] == "ENG"
    assert body["account_user_id"] == "00000000-0000-4000-8000-000000000011"
    assert body["account_role"] == "new_hire"
    caps = body["workflow_capabilities"]
    assert caps["can_upload"] is True and caps["always_requires_review"] is True
    assert caps["allowed_doc_types"] == ["ojt_guide", "standard_template", "benchmark_reference"]
    assert caps["allowed_security_levels"] == ["B", "C"]
    assert caps["can_review"] is False and caps["can_self_approve"] is False
    assert caps["document_actions"] == [] and caps["features"] == []


# --- 검사기가 어긋남을 잡는지 ---------------------------------------------------------------------------------------

VIEW = {"job_id": "j", "doc_id": "IT-FIN-008", "status": "published", "doc_version": "v1.2", "version_id": "v", "queue_position": None,
        "errors": [], "warnings": [], "accepted_at": "2026-12-03T10:00:00+09:00", "finished_at": None, "trace_id": "adm-1", "source_format": "md",
        "reject_reason": None}


@pytest.mark.parametrize("change, found", [
    ({}, []),
    ({"status": "done"}, ["$.status"]),                  # 값 목록 밖
    ({"queue_position": "1"}, ["$.queue_position"]),     # 타입
    ({"extra": 1}, ["$.extra: 스키마에 없는 필드"]),      # 문서에 없는 필드
    ({"errors": [1]}, ["$.errors[0]"]),                  # 배열 항목
])
def test_validator_catches_value_type_and_field_mismatches(change, found):
    got = errors({"$ref": "#/components/schemas/JobView"}, VIEW | change, PIPELINE)
    assert bool(got) == bool(found) and all(any(g.startswith(f) for f in found) for g in got), got
    missing = dict(VIEW)
    del missing["doc_id"]
    assert errors({"$ref": "#/components/schemas/JobView"}, missing, PIPELINE) == ["$.doc_id: 빠짐"]


def test_validator_catches_a_qa_body_that_fits_no_result_shape():
    schema = API["paths"]["/api/v1/qa/answers"]["post"]["responses"]["200"]["content"]["application/json"]["schema"]
    ok = {"result": "insufficient_evidence", "message": "m", "notices": [], "suggested_questions": [], "related_laws": [],
          "status": {"complete": True, "is_fallback": False, "reason_codes": []}, "trace_id": "qa-1"}
    assert errors(schema, ok, API) == []
    assert errors(schema, ok | {"result": "answered"}, API)  # answered 모양이 아님(header·answer 등 없음)


def test_qa_request_multiturn_history_schema_matches_contract():
    schemas = API["components"]["schemas"]
    qa_req = schemas["QARequest"]["properties"]
    assert "history" in qa_req and "previous_query" in qa_req
    assert qa_req["history"]["type"] == "array"
    assert qa_req["history"]["default"] == []
    assert qa_req["history"]["description"] == "기본 6개, 회사 설정에 따라 다름"
    assert qa_req["history"]["items"] == {"$ref": "#/components/schemas/ConversationTurn"}
    turn = schemas["ConversationTurn"]["properties"]
    assert turn["role"]["enum"] == ["user", "assistant"]
    assert turn["content"]["minLength"] == 1 and turn["content"]["description"] == "기본 500자, 회사 설정에 따라 다름"


def test_problems_flags_undocumented_status_media_type_and_sse_data():
    path = UPLOADS + "/j1"
    assert problems(PIPELINE, "GET", path, 418, "application/json", b"{}")[0].endswith("가 OpenAPI 응답에 없음(있는 것 "
                                                                                     "['200', '401', '403', '404', '500', '503'])")
    assert "본문 종류 text/html" in problems(PIPELINE, "GET", path, 200, "text/html", b"")[0]
    assert problems(PIPELINE, "GET", "/not/in/spec", 418, "text/html", b"") == []
    good = f"event: status\ndata: {json.dumps(VIEW)}\n\n: ping\n\n".encode()
    sse_headers = {"cache-control": "no-cache", "x-accel-buffering": "no"}
    assert problems(PIPELINE, "GET", path + "/events", 200, "text/event-stream; charset=utf-8", good, sse_headers) == []
    assert "머리글 ['X-Accel-Buffering'] 가 응답에 없음" in problems(PIPELINE, "GET", path + "/events", 200, "text/event-stream", good,
                                                                  {"cache-control": "no-cache"})[0]
    assert "머리글 X-Accel-Buffering 값" in problems(PIPELINE, "GET", path + "/events", 200, "text/event-stream", good,
                                                   sse_headers | {"x-accel-buffering": "yes"})[0]
    bad = f"event: status\ndata: {json.dumps(VIEW | {'status': 'done'})}\n\n".encode()
    assert problems(PIPELINE, "GET", path + "/events", 200, "text/event-stream", bad, sse_headers)
    assert "$.event" in problems(PIPELINE, "GET", path + "/events", 200, "text/event-stream",
                                 good.replace(b"event: status", b"event: other"), sse_headers)[0]
    assert "SSE data 가 JSON 이 아님" in problems(PIPELINE, "GET", path + "/events", 200, "text/event-stream",
                                                 b"event: status\ndata: not-json\n\n", sse_headers)[0]
    assert "SSE 이벤트가 없음" in problems(PIPELINE, "GET", path + "/events", 200, "text/event-stream",
                                           b": ping\n\n", sse_headers)[0]


def test_sse_items_join_multiline_data_and_skip_comments():
    assert sse_items(": ping\n\nevent: status\ndata: a\ndata: b\n\n") == [{"event": "status", "data": "a\nb"}]


def test_unreachable_422_is_not_documented_for_status_and_events():
    """조회 · SSE 는 경로 인자(job_id 문자열)뿐이라 422 가 나올 수 없음 — FastAPI 기본 422 를 뺐는지."""
    for path in (UPLOADS + "/{job_id}", UPLOADS + "/{job_id}/events"):
        assert "422" not in PIPELINE["paths"][path]["get"]["responses"]


def test_upload_and_status_document_the_same_warning_array_type():
    models = PIPELINE["components"]["schemas"]
    for name in ("Accepted", "JobView"):
        schema = models[name]
        assert "warnings" in schema["required"]
        warnings = schema["properties"]["warnings"]
        assert (warnings["type"], warnings["items"]["type"]) == ("array", "string")
    assert "WARN:UNKNOWN_KEY:redacted" in models["Accepted"]["properties"]["warnings"]["description"]


def test_headers_are_documented():
    """401 의 WWW-Authenticate(RFC 9110), SSE 의 Cache-Control · X-Accel-Buffering(약속서 03E 4.2). 실제 응답은 검사기가 봄."""
    for spec in (API, PIPELINE):
        for item in spec["paths"].values():
            for op in item.values():
                if "401" in op["responses"]:
                    assert "WWW-Authenticate" in op["responses"]["401"]["headers"]
    for (method, path), codes in CODES.items():
        documented = spec_of(path)["paths"][path][method.lower()]["responses"]
        assert ("429" in documented) == (429 in codes)
        if 429 in codes:
            assert documented["429"]["headers"]["Retry-After"]["schema"] == {"type": "integer", "minimum": 1}
    sse = PIPELINE["paths"][UPLOADS + "/{job_id}/events"]["get"]["responses"]["200"]["headers"]
    assert set(sse) == {"Cache-Control", "X-Accel-Buffering"}
    doc = API["paths"]["/api/v1/documents/{doc_id}"]["get"]["responses"]["200"]
    assert doc["headers"]["Cache-Control"]["schema"] == {"type": "string", "const": "private, no-store"}
    assert "머리글 Cache-Control 값" in problems(API, "GET", "/api/v1/documents/T-PUB", 200, "application/json", b"{}",
                                                 {"Cache-Control": "public"})[0]


def test_upload_request_body_is_documented():
    body = PIPELINE["paths"][UPLOADS]["post"]["requestBody"]["content"]["multipart/form-data"]["schema"]
    assert body["required"] == ["file", "mode"] and body["properties"]["file"]["format"] == "binary"
    assert {"doc_id", "reason", "effective_to", "title", "allowed_depts", "security_level"} <= set(body["properties"])


def test_value_lists_from_the_spec_are_shown_in_swagger():
    """doc_type 4값 · source_tier 1 · 2 · reason_codes 4값(약속서 00 3 · 5절). Swagger 에만 — 응답 검증은 넓은 타입 그대로(D9)."""
    s = API["components"]["schemas"]
    for model in ("DocumentHit", "Evidence", "DocumentResponse"):
        assert s[model]["properties"]["doc_type"]["enum"] == ["official_policy", "standard_template", "ojt_guide", "benchmark_reference"]
        assert s[model]["properties"]["source_tier"]["enum"] == [1, 2]
    assert s["Excerpt"]["properties"]["doc_type"]["enum"] and s["Status"]["properties"]["reason_codes"]["items"]["enum"] == [
        "EMBEDDING_UNAVAILABLE", "LLM_UNAVAILABLE", "LLM_TIMEOUT", "LLM_SATURATED"]


def test_term_card_requires_a_string_owner_in_swagger():
    schema = API["components"]["schemas"]["TermCard"]
    assert "dept_owner" in schema["required"]
    assert schema["properties"]["dept_owner"]["type"] == "string"
    assert "anyOf" not in schema["properties"]["dept_owner"]


def test_document_hit_does_not_validate_against_the_swagger_enum():
    hit = DocumentHit(doc_id="TEST-1", title="시험", dept_owner="FIN", dept_name="재무",
                      doc_type="future_doc_type", source_tier=1, version_id=uuid.UUID(int=1),
                      doc_version="v1.0", effective_from="2026-12-01", version_badge=None, snippets=[])
    assert hit.model_dump()["doc_type"] == "future_doc_type"


def test_pipeline_openapi_references_resolve_after_removing_unused_components():
    def references(node):
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "$ref":
                    yield value
                else:
                    yield from references(value)
        elif isinstance(node, list):
            for value in node:
                yield from references(value)

    models = PIPELINE["components"]["schemas"]
    assert not {"HTTPValidationError", "ValidationError"} & models.keys()
    for ref in references(PIPELINE):
        assert ref.startswith("#/")
        target = PIPELINE
        for segment in ref[2:].split("/"):
            target = target[segment.replace("~1", "/").replace("~0", "~")]
    schema = PIPELINE["paths"][UPLOADS]["post"]["responses"]["422"]["content"]["application/json"]["schema"]
    assert schema == {"$ref": "#/components/schemas/IssuesError"}
    detail = models["IssuesDetail"]["properties"]["issues"]
    assert (detail["type"], detail["items"]["type"]) == ("array", "string")


def test_acl_denied_403_needs_the_department_fields():
    schema = API["paths"]["/api/v1/documents/{doc_id}"]["get"]["responses"]["403"]["content"]["application/json"]["schema"]
    common = {"message": "m", "trace_id": "t"}
    dept = {"dept_owner": "HR", "dept_name": "인사", "text": "협조전"}
    assert errors(schema, {"error": {"code": "ACL_DENIED", **common}}, API)
    assert not errors(schema, {"error": {"code": "ACL_DENIED", **common, **dept}}, API)
    assert not errors(schema, {"error": {"code": "ACCOUNT_EXPIRED", **common}}, API)  # 계정 때문에 막힌 것은 부서 안내가 없음


def test_job_view_fields_are_in_the_order_job_view_sends():
    """응답 모델이 JSON 순서를 바꾸지 않게: 모델 필드 순서 = Job.view() 키 순서."""
    assert list(JobView.model_fields) == list(Job("j", "u", "D", None, None, None).view())


def test_the_answer_503_says_the_record_could_not_be_kept():
    assert "답변 기록을 남기지 못함" in API["paths"]["/api/v1/qa/answers"]["post"]["responses"]["503"]["description"]


def test_unit_requests_fail_when_a_response_is_not_in_openapi():
    """검사 고리가 꺼지면 이 시험이 실패: 문서에서 401 을 지우고 401 을 받으면 요청 도우미가 AssertionError."""
    app = create_api_app()
    app.state.active_pack = "it_service"
    app.openapi()["paths"]["/api/v1/qa/answers"]["post"]["responses"].pop("401")
    with pytest.raises(AssertionError, match="401 가 OpenAPI 응답에 없음"):
        post(app, "/api/v1/qa/answers", {"question": "q"})
