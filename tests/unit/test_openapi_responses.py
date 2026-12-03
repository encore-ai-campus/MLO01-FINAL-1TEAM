"""Swagger(OpenAPI)가 명세와 같은지: 경로마다 명세의 상태 코드 · 오류 코드가 응답 문서에 있는지, 그리고 응답 검사기(openapi_check)가
어긋남을 실제로 잡는지. 실제 응답이 문서와 맞는지는 단위 · 통합 시험의 요청 도우미가 모든 응답에 검사함(asgi_client · 통합 conftest)."""
import json

import pytest
from openapi_check import SPEC, errors, problems, sse_items

from rag_api.main import create_app as create_api_app
from rag_pipeline.main import create_app as create_pipeline_app

UPLOADS = "/admin/v1/ingestion/uploads"
# 명세(docs/api/*.md)의 상태 코드 → 그 코드의 오류 코드(설명에 있어야 함). 공통 오류는 api/common.md 4.2 · 4.3
COMMON = {401: ["UNAUTHENTICATED"], 429: ["RATE_LIMITED"], 500: ["INTERNAL_ERROR"], 503: ["SERVICE_UNAVAILABLE"]}
CODES = {
    ("POST", "/api/v1/search/documents"): {200: [], 413: [], 422: ["VALIDATION_FAILED"], **COMMON},
    ("POST", "/api/v1/qa/answers"): {200: [], 403: ["ACCOUNT_PENDING", "ACCOUNT_REJECTED", "ACCOUNT_INACTIVE"], 413: [],
                                     422: ["VALIDATION_FAILED"], **COMMON},
    ("GET", "/api/v1/documents/{doc_id}"): {200: [], 403: ["ACL_DENIED"], 404: ["NOT_FOUND"], 422: ["VALIDATION_FAILED"], **COMMON},
    ("POST", UPLOADS): {202: [], 400: ["VALIDATION_FAILED"], 401: ["UNAUTHENTICATED"],
                        403: ["ROLE_REQUIRED", "ACCOUNT_PENDING", "ACCOUNT_REJECTED"], 404: ["NOT_FOUND"], 409: ["CONFLICT"], 413: [],
                        422: ["VALIDATION_FAILED"], 500: ["INTERNAL_ERROR"], 503: ["SERVICE_UNAVAILABLE"]},
    ("GET", UPLOADS + "/{job_id}"): {200: [], 401: ["UNAUTHENTICATED"], 404: ["NOT_FOUND"], 500: ["INTERNAL_ERROR"],
                                     503: ["SERVICE_UNAVAILABLE"]},
    ("GET", UPLOADS + "/{job_id}/events"): {200: [], 401: ["UNAUTHENTICATED"], 404: ["NOT_FOUND"], 500: ["INTERNAL_ERROR"],
                                            503: ["SERVICE_UNAVAILABLE"]},
}
API, PIPELINE = create_api_app().openapi(), create_pipeline_app().openapi()


def spec_of(path: str) -> dict:
    return PIPELINE if path.startswith("/admin/") else API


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


@pytest.mark.parametrize("route", sorted(CODES))
def test_error_bodies_are_the_common_error_shape(route):
    """JSON 오류 응답은 모두 `{"error": {code, message, trace_id, …}}`(api/common.md 4.2). 422 의 FastAPI 기본(detail)은 남지 않음."""
    method, path = route
    spec = spec_of(path)
    for status, doc in spec["paths"][path][method.lower()]["responses"].items():
        if int(status) >= 400:
            body = {"error": {"code": "X", "message": "m", "trace_id": "t"}}
            if "ACL_DENIED" in doc["description"]:
                body["error"] |= {"dept_owner": "HR", "dept_name": "인사", "text": "협조전"}
            assert not errors(doc["content"]["application/json"]["schema"], body, spec), (route, status)
            assert errors(doc["content"]["application/json"]["schema"], {"detail": []}, spec), (route, status)


def test_sse_route_documents_status_events_with_the_job_view_body():
    doc = PIPELINE["paths"][UPLOADS + "/{job_id}/events"]["get"]["responses"]["200"]["content"]["text/event-stream"]["itemSchema"]
    assert doc["properties"]["event"]["const"] == "status"
    assert doc["properties"]["data"]["contentSchema"] == {"$ref": "#/components/schemas/JobView"}


# --- 검사기가 어긋남을 잡는지 ---------------------------------------------------------------------------------------

VIEW = {"job_id": "j", "doc_id": "IT-FIN-008", "status": "published", "doc_version": "v1.2", "version_id": "v", "queue_position": None,
        "errors": [], "warnings": [], "accepted_at": "2026-12-03T10:00:00+09:00", "finished_at": None, "trace_id": "adm-1"}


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


def test_problems_flags_undocumented_status_media_type_and_sse_data():
    path = UPLOADS + "/j1"
    assert problems(PIPELINE, "GET", path, 418, "application/json", b"{}")[0].endswith("가 OpenAPI 응답에 없음(있는 것 "
                                                                                     "['200', '401', '403', '404', '422', '500', '503'])")
    assert "본문 종류 text/html" in problems(PIPELINE, "GET", path, 200, "text/html", b"")[0]
    assert problems(PIPELINE, "GET", "/not/in/spec", 418, "text/html", b"") == []
    good = f"event: status\ndata: {json.dumps(VIEW)}\n\n: ping\n\n".encode()
    assert problems(PIPELINE, "GET", path + "/events", 200, "text/event-stream; charset=utf-8", good) == []
    bad = f"event: status\ndata: {json.dumps(VIEW | {'status': 'done'})}\n\n".encode()
    assert problems(PIPELINE, "GET", path + "/events", 200, "text/event-stream", bad)


def test_sse_items_join_multiline_data_and_skip_comments():
    assert sse_items(": ping\n\nevent: status\ndata: a\ndata: b\n\n") == [{"event": "status", "data": "a\nb"}]
