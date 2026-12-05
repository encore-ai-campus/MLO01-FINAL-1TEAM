"""두 앱의 OpenAPI 경로·메서드가 API 명세의 목록과 정확히 같은지(빠진 것도, 표에 없는 것도 실패).
원본은 docs/api.md 1절, 바꾸면 함께. docs/ 는 git 에 올리지 않아 표를 여기에 그대로 둠. DB·토크나이저 없이 앱 객체만 만듦(lifespan 을 돌리지 않음).
로컬 인증 모듈(tests/local_auth, 임시)은 본체 앱과 별개 앱 팩토리라 이 시험의 앱에 경로를 더하지 않음."""
import pytest

from rag_api.main import create_app as create_api_app
from rag_pipeline.main import create_app as create_pipeline_app

SPEC = {  # docs/api.md 1절 "목록"의 메서드 · 경로
    "rag_api": {
        ("POST", "/api/v1/search/documents"),
        ("POST", "/api/v1/qa/answers"),
        ("GET", "/api/v1/documents/{doc_id}"),
    },
    "rag_pipeline": {
        ("POST", "/admin/v1/ingestion/uploads"),
        ("GET", "/admin/v1/ingestion/uploads/{job_id}"),
        ("GET", "/admin/v1/ingestion/uploads/{job_id}/events"),
    },
}
HTTP_METHODS = {"get", "put", "post", "delete", "options", "head", "patch", "trace"}


def served(app) -> set[tuple[str, str]]:
    return {(m.upper(), path) for path, item in app.openapi()["paths"].items() for m in item if m in HTTP_METHODS}


@pytest.mark.parametrize("name, factory", [("rag_api", create_api_app), ("rag_pipeline", create_pipeline_app)])
def test_openapi_paths_and_methods_match_the_api_spec_table(name, factory):
    got, want = served(factory()), SPEC[name]
    assert (got - want, want - got) == (set(), set()), f"표에 없는 경로·메서드={sorted(got - want)}, 빠진 경로·메서드={sorted(want - got)}"


def test_the_check_catches_a_missing_and_an_extra_route():
    """비교가 실제로 어긋남을 잡는지: 앱에 표에 없는 경로를 더하고, 표에는 있지만 앱에 없는 경로를 하나 더 적어 봄."""
    app = create_api_app()
    app.add_api_route("/api/v1/extra", lambda: None, methods=["GET"])
    assert served(app) - SPEC["rag_api"] == {("GET", "/api/v1/extra")}
    assert (SPEC["rag_api"] | {("GET", "/api/v1/nope")}) - served(create_api_app()) == {("GET", "/api/v1/nope")}
