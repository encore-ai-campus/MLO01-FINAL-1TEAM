"""회사가 더한 낱말(`question_words`)을 정책 API 로 저장하면 떠 있는 앱 둘이 다음 질문부터 쓰는지, 답변 기록에 그 판이 남는지.

실제 PostgreSQL + `rag_app`. 앱은 한 번씩만 띄우고 설정은 `PUT` 으로만 바꾼다.
"""
import asyncio
import json

from integration_common import keep_process_dictionary  # noqa: F401 (저절로 도는 fixture)
from test_api_policy_settings import _policy_audits, _resolver
from test_api_rate_limits import http
from test_api_request_limits import QA, Setting, running

from rag_api import main as api_main
from rag_api.audit.later import drain
from rag_shared.policy_settings import DEFAULTS

EMPLOYEE = {"x-actor": "employee_fin"}
NONE = DEFAULTS["question_words"].model_dump(mode="json")
QUESTION = "안식월 며칠 남았어?"


def test_both_running_apps_read_the_words_from_the_next_question(monkeypatch):
    async def run():
        async with running(monkeypatch) as (owner, _, client, _):
            monkeypatch.setenv("SETTINGS_REFRESH_S", "0.2")
            monkeypatch.setenv("DATABASE_URL", client._transport.app.state.cfg.database_url)
            other = api_main.create_app(auth_resolver=_resolver())
            async with other.router.lifespan_context(other), http(other) as second:
                async def kinds(app):
                    body = (await app.post(QA, headers=EMPLOYEE, json={"question": QUESTION})).json()
                    return [n["kind"] for n in body["notices"]], body["trace_id"]
                assert [(await kinds(app))[0] for app in (client, second)] == [[], []]
                rule = Setting(client, "question_words")
                assert (await rule.put(200, NONE | {"leave": ["안식월"]}))["sync_details"] == {"app": "synced", "pipe": None}
                guided, trace = await kinds(client)
                assert guided == ["personal_data_guide"]
                async with asyncio.timeout(5):
                    while (await kinds(second))[0] != ["personal_data_guide"]:
                        await asyncio.sleep(0.1)
                assert (await rule.put(422, NONE | {"leave": ["안"]}))["error"]["field"] == "value.leave.0"
                await rule.put(200, NONE)
                assert (await kinds(client))[0] == []
                await drain()
            run = json.loads(await owner.fetchval("SELECT run::text FROM answer_run WHERE trace_id = $1", trace))
            assert run["versions"]["policy"]["question_words"] == 1  # 같은 질문에 다른 갈래로 답한 까닭
            assert [a["key"] for a in await _policy_audits(owner)] == ["question_words"] * 2
    asyncio.run(run())
