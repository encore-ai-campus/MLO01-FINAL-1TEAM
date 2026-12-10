"""본체만 띄운 앱(인증 모듈 없음, 인증분리 계획 1.1·3절): 모든 요청이 비로그인이라 공개 문서만 보이고 AI 답변은 401.
다른 DB 시험(test_api_search·test_api_qa)은 요청자를 바꿔 끼우지만(requester.py) 여기서는 바꿔 끼우지 않음."""
import pytest
from integration_accounts import LOGIN
from test_retrieve import PUBLIC

SEARCH = {"query": "회사 규정 출장비 정산 기준", "limit": 30}


def test_body_only_app_is_anonymous_public_search_and_401_answer(api):
    async def run(client, conn):
        # 어떤 헤더를 보내도(토큰·부서·역할) 요청자는 늘 비로그인
        for headers in ({}, {"Authorization": "Bearer abc.def.ghi"}, {"X-Dept-Code": "HR", "X-Role": "ADMIN", "X-Test-User": LOGIN["admin"]}):
            r = await client.post("/api/v1/search/documents", json=SEARCH, headers=headers)
            assert r.status_code == 200, headers
            docs = {d["doc_id"] for d in r.json()["documents"]} | {d["doc_id"] for d in r.json()["reference_templates"]}
            assert docs and docs <= PUBLIC, headers
            r = await client.post("/api/v1/qa/answers", json={"question": "출장비 정산 기준"}, headers=headers)
            assert (r.status_code, r.json()["error"]["code"], r.headers["www-authenticate"]) == (401, "UNAUTHENTICATED", "Bearer"), headers
        # 존재 공개 안내도 비로그인에는 가지 않음
        assert not any(n["kind"] == "discoverable" for n in (await client.post("/api/v1/search/documents", json=SEARCH)).json()["notices"])
    api(run)


def test_integration_requests_fail_when_a_response_is_not_in_openapi(api):
    """검사 고리가 꺼지면 이 시험이 실패: 문서에서 401 을 지우고 401 을 받으면 응답 고리가 AssertionError."""
    async def run(client, conn):
        client._transport.app.openapi()["paths"]["/api/v1/qa/answers"]["post"]["responses"].pop("401")
        with pytest.raises(AssertionError, match="401 가 OpenAPI 응답에 없음"):
            await client.post("/api/v1/qa/answers", json={"question": "출장비"})
    api(run)
