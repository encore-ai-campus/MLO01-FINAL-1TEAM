"""실제 응답이 그 경로의 OpenAPI 응답 문서와 맞는지(상태 코드 · 본문 종류 · 본문 스키마). 단위 · 통합 시험의 요청 도우미가
모든 응답에 부름. jsonschema 를 새로 들이지 않으려고 FastAPI · pydantic 이 만드는 스키마에 쓰는 낱말만 봄(형식 · 길이 제한은 안 봄).
API 명세 목록(SPEC)에 없는 경로(시험이 더한 경로 등)는 보지 않음."""
import json
import re

SPEC = {  # docs/api.md 1절 "목록"의 메서드 · 경로. docs/ 는 git 에 올리지 않아 표를 여기에 그대로 둠, 바꾸면 함께
    "rag_api": {
        ("POST", "/api/v1/search/documents"),
        ("POST", "/api/v1/search/archive"),
        ("POST", "/api/v1/qa/answers"),
        ("GET", "/api/v1/ojt/questions"),
        ("POST", "/api/v1/feedback"),
        ("GET", "/admin/v1/feedback"),
        ("GET", "/admin/v1/feedback/golden-candidates/export"),
        ("GET", "/admin/v1/feedback/{feedback_id}"),
        ("PATCH", "/admin/v1/feedback/{feedback_id}"),
        ("GET", "/admin/v1/ojt/questions"),
        ("PUT", "/admin/v1/departments/{dept_code}/ojt-questions"),
        ("PUT", "/admin/v1/ojt/public-questions"),
        ("GET", "/admin/v1/packs"),
        ("PUT", "/admin/v1/packs/active"),
        ("GET", "/admin/v1/documents"),
        ("GET", "/admin/v1/documents/restore-jobs/{job_id}"),
        ("GET", "/admin/v1/documents/{doc_id}"),
        ("GET", "/admin/v1/documents/{doc_id}/versions/{version_id}/diff"),
        ("GET", "/admin/v1/documents/{doc_id}/versions/{version_id}/markdown"),
        ("POST", "/admin/v1/documents/{doc_id}/versions/{version_id}/approve"),
        ("POST", "/admin/v1/documents/{doc_id}/versions/{version_id}/reject"),
        ("POST", "/admin/v1/documents/{doc_id}/abandon"),
        ("POST", "/admin/v1/documents/{doc_id}/unpublish"),
        ("POST", "/admin/v1/documents/{doc_id}/extend"),
        ("POST", "/admin/v1/documents/{doc_id}/expire"),
        ("POST", "/admin/v1/documents/{doc_id}/verify"),
        ("POST", "/admin/v1/documents/{doc_id}/rollback"),
        ("POST", "/admin/v1/documents/{doc_id}/reactivate"),
        ("PATCH", "/admin/v1/documents/{doc_id}/acl"),
        ("POST", "/admin/v1/documents/{doc_id}/acl/rollback"),
        ("PUT", "/admin/v1/documents/{doc_id}/discoverable"),
        ("GET", "/admin/v1/ontology/concepts"),
        ("POST", "/admin/v1/ontology/concepts"),
        ("PATCH", "/admin/v1/ontology/concepts/{concept_id}"),
        ("POST", "/admin/v1/ontology/concepts/{concept_id}/revoke"),
        ("GET", "/api/v1/documents/{doc_id}"),
        ("GET", "/api/v1/documents/{doc_id}/compare"),  # 1.0 밖(지난 판 비교표)
        ("GET", "/admin/v1/audit-logs"),
        ("GET", "/admin/v1/audit-logs/export"),
        ("GET", "/admin/v1/settings/policies"),  # 1.0 밖(정책 설정화 계획 0.3)
        ("PUT", "/admin/v1/settings/policies/{key}"),
        ("GET", "/admin/v1/ontology/candidates"),  # 1.0 밖(정책 설정화 계획 2.1)
        ("GET", "/admin/v1/ontology/candidates/{task_id}"),
        ("POST", "/admin/v1/ontology/candidates/{task_id}/approve"),
        ("POST", "/admin/v1/ontology/candidates/{task_id}/reject"),
        ("GET", "/admin/v1/ontology/relations"),  # 1.0 밖(관계 거두기와 충돌 쌍)
        ("POST", "/admin/v1/ontology/relations/{assertion_id}/revoke"),
        ("POST", "/admin/v1/ontology/relations/{assertion_id}/restore"),
        ("GET", "/admin/v1/departments"),
        ("POST", "/admin/v1/departments"),
        ("PATCH", "/admin/v1/departments/{dept_code}"),
        ("GET", "/admin/v1/review-tasks/{task_id}"),
        ("POST", "/admin/v1/review-tasks/{task_id}/decision"),
        ("GET", "/admin/v1/ontology/unregistered-terms"),
        ("GET", "/admin/v1/ontology/relation-types"),
        ("POST", "/admin/v1/ontology/relation-types"),
        ("PATCH", "/admin/v1/ontology/relation-types/{relation_type}"),
        ("GET", "/admin/v1/conflicts"),
        ("POST", "/admin/v1/conflicts"),
        ("GET", "/admin/v1/conflicts/candidates"),
        ("GET", "/admin/v1/conflicts/candidates/{task_id}"),
        ("POST", "/admin/v1/conflicts/candidates/{task_id}/approve"),
        ("POST", "/admin/v1/conflicts/candidates/{task_id}/reject"),
        ("PATCH", "/admin/v1/conflicts/{conflict_id}"),
        ("POST", "/admin/v1/conflicts/{conflict_id}/confirm"),
        ("POST", "/admin/v1/conflicts/{conflict_id}/revoke"),
        ("POST", "/admin/v1/ontology/requests"),  # 1.0 밖(계획 2.2, 빼면 이 세 줄도)
        ("GET", "/admin/v1/ontology/requests/mine"),
        ("GET", "/admin/v1/ontology/requests/concepts"),
        ("GET", "/admin/v1/accounts"),  # 1.0 밖(계정 찾기와 바꾸기, 빼면 이 여덟 줄도)
        ("PUT", "/admin/v1/accounts/{user_id}/role"),
        ("PUT", "/admin/v1/accounts/{user_id}/access-end-date"),
        ("POST", "/admin/v1/accounts/{user_id}/deactivate"),
        ("POST", "/admin/v1/accounts/{user_id}/reactivate"),
        ("PATCH", "/admin/v1/accounts/{user_id}/extra-depts"),
        ("POST", "/admin/v1/accounts/{user_id}/dept-grants"),
        ("POST", "/admin/v1/accounts/{user_id}/dept-grants/{grant_id}/revoke"),
        ("GET", "/admin/v1/review-tasks"),  # 1.0 밖(할 일 목록)
        ("GET", "/api/v1/laws"),  # 1.0 밖(법령 조회)
        ("GET", "/api/v1/laws/{law_id}"),
        ("POST", "/api/v1/capture/text"),  # 1.0 밖(캡처로 묻기)
    },
    "rag_pipeline": {
        ("POST", "/admin/v1/ingestion/uploads"),
        ("GET", "/admin/v1/ingestion/uploads/{job_id}"),
        ("GET", "/admin/v1/ingestion/uploads/{job_id}/events"),
        ("GET", "/admin/v1/ingestion/uploads/{doc_id}/versions/{version_id}/original"),
    },
}
SPEC_ROUTES = set().union(*SPEC.values())

TYPES = {"string": str, "integer": int, "number": (int, float), "boolean": bool, "array": list, "object": dict, "null": type(None)}


def errors(schema: dict, value, root: dict, at: str = "$") -> list[str]:
    """value 가 schema 에 맞지 않는 곳들. 비면 맞음."""
    if "$ref" in schema:
        return errors(root["components"]["schemas"][schema["$ref"].rsplit("/", 1)[1]], value, root, at)
    if "anyOf" in schema or "oneOf" in schema:
        options = schema.get("anyOf") or schema["oneOf"]
        fits = sum(not errors(s, value, root, at) for s in options)
        if fits == 0 or ("oneOf" in schema and fits > 1):
            return [f"{at}: 고를 수 있는 모양 {len(options)}개 중 맞는 것 {fits}개"]
    out = [e for s in schema.get("allOf", []) for e in errors(s, value, root, at)]
    if "const" in schema and value != schema["const"]:
        out.append(f"{at}: {value!r} != const {schema['const']!r}")
    if "enum" in schema and value not in schema["enum"]:
        out.append(f"{at}: {value!r} 가 enum 밖")
    if t := schema.get("type"):
        kinds = t if isinstance(t, list) else [t]
        if not any(isinstance(value, TYPES[k]) and not (k in ("integer", "number") and isinstance(value, bool)) for k in kinds):
            return [*out, f"{at}: {type(value).__name__} 는 {t} 가 아님"]
    if isinstance(value, dict):
        props = schema.get("properties", {})
        out += [f"{at}.{k}: 빠짐" for k in schema.get("required", []) if k not in value]
        for k, v in value.items():
            if k in props:
                out += errors(props[k], v, root, f"{at}.{k}")
            elif schema.get("additionalProperties") is False or ("properties" in schema and "additionalProperties" not in schema):
                out.append(f"{at}.{k}: 스키마에 없는 필드")  # pydantic 모델은 모르는 필드를 내지 않음(extra=allow 만 true)
            elif isinstance(schema.get("additionalProperties"), dict):
                out += errors(schema["additionalProperties"], v, root, f"{at}.{k}")
    if isinstance(value, list) and "items" in schema:
        out += [e for i, v in enumerate(value) for e in errors(schema["items"], v, root, f"{at}[{i}]")]
    return out


def _operation(spec: dict, method: str, path: str) -> dict | None:
    for template, item in spec["paths"].items():
        if ((method.upper(), template) in SPEC_ROUTES and re.fullmatch(re.sub(r"\{[^}]+\}", "[^/]+", template), path)
                and method.lower() in item):
            return item[method.lower()]
    return None


def sse_items(text: str) -> list[dict]:
    """`event: …` · `data: …` 줄 묶음을 항목으로. `:` 로 시작하는 줄(keep-alive)은 뺌."""
    items = []
    for block in text.replace("\r\n", "\n").split("\n\n"):
        item = {}
        for line in block.split("\n"):
            if line and not line.startswith(":") and ":" in line:
                k, v = line.split(":", 1)
                item[k] = item.get(k, "") + ("\n" if k in item else "") + v.removeprefix(" ")
        if item:
            items.append(item)
    return items


def problems(spec: dict, method: str, path: str, status: int, content_type: str, body: bytes, headers=None) -> list[str]:
    """응답 하나가 문서와 어긋나는 곳들. 선언된 머리글의 존재와 고정값도 확인함."""
    op = _operation(spec, method, path)
    if op is None:
        return []
    doc = op["responses"].get(str(status))
    if doc is None:
        return [f"{method} {path}: {status} 가 OpenAPI 응답에 없음(있는 것 {sorted(op['responses'])})"]
    media = content_type.split(";")[0].strip()
    if media not in doc.get("content", {}):
        return [f"{method} {path} {status}: 본문 종류 {media} 가 문서({sorted(doc.get('content', {}))})와 다름"]
    content = doc["content"][media]
    where = f"{method} {path} {status}"
    header_values = {name.lower(): value for name, value in (headers or {}).items()}
    declared_headers = doc.get("headers", {})
    if missing := [h for h in declared_headers if h.lower() not in header_values]:
        return [f"{where}: 문서의 머리글 {missing} 가 응답에 없음"]
    for name, entry in declared_headers.items():
        schema = entry.get("schema", {})
        if "const" in schema and header_values[name.lower()] != schema["const"]:
            return [f"{where}: 머리글 {name} 값이 {schema['const']!r} 가 아님"]
    if media == "application/json":
        return [f"{where} {e}" for e in errors(content["schema"], json.loads(body), spec)]
    if media == "text/event-stream":
        text = body.decode()
        out = [f"{where} {e}" for e in errors(content["schema"], text, spec)]
        item_schema = content["x-sse-event-schema"]
        data_schema = item_schema["properties"]["data"]["contentSchema"]
        items = sse_items(text)
        if not items:
            return [*out, f"{where}: SSE 이벤트가 없음"]
        for item in items:
            out += [f"{where} {e}" for e in errors(item_schema, item, spec)]
            if "data" in item:
                try:
                    data = json.loads(item["data"])
                except json.JSONDecodeError:
                    out.append(f"{where}: SSE data 가 JSON 이 아님")
                else:
                    out += [f"{where} data {e}" for e in errors(data_schema, data, spec)]
        return out
    return []  # text/plain 등: 글이면 됨


def check(app, response) -> None:
    """httpx 응답을 그 앱의 OpenAPI 로 검사해 어긋나면 AssertionError."""
    req = response.request
    found = problems(app.openapi(), req.method, req.url.path, response.status_code, response.headers.get("content-type", ""),
                     response.content, response.headers)
    assert not found, "\n".join(found)
