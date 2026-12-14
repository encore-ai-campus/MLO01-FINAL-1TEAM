"""단위 시험 공용 도우미: 앱을 lifespan 없이 ASGI 로 부름(ASGITransport 는 lifespan 을 돌리지 않아 상태는 시험이
app.state 에 직접 둠). conftest 가 아닌 것은 tests/unit · tests/integration 두 conftest 가 같은 모듈 이름 `conftest` 를 써서
`from conftest import` 가 어느 쪽을 가져갈지 수집 순서에 달리기 때문(통합 쪽 공용 값은 integration/integration_common.py)."""
import asyncio

import httpx

import openapi_check


def request(app, method: str, path: str, **kw) -> httpx.Response:
    async def go():
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            return await c.request(method, path, **kw)
    res = asyncio.run(go())
    openapi_check.check(app, res)  # 모든 응답이 그 경로의 OpenAPI 응답 문서와 맞는지(Swagger = 실제)
    return res


def post(app, path: str, body, headers=None) -> httpx.Response:
    return request(app, "POST", path, json=body, headers=headers or {})
