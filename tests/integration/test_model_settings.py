"""모델을 고르는 설정을 정책 API 로 저장: 표에 있고 관문을 지난 그 자리의 판만."""
import asyncio

from integration_common import keep_process_dictionary  # noqa: F401 (저절로 도는 fixture)
from test_api_policy_settings import _policy_audits
from test_api_request_limits import Setting, running
from trial_model import chosen, model_text, ref, register

from rag_shared.models.slots import SLOTS, setting_key
from rag_shared.policy_settings import KEYS

NONE = chosen()


def test_only_a_registered_version_that_passed_can_be_chosen(monkeypatch):
    async def run():
        async with running(monkeypatch) as (owner, app, client, _):
            text = model_text()
            good = await register(owner, text)
            failed = await register(owner, text, 2, passed=False)
            other_slot = await register(owner, text, 3, slot="secret_test")
            broken = await register(owner, '{"slot": "ranking"}', 4)
            rule = Setting(client, "model_ranking")
            for wrong in (ref(text, 9), good.model_copy(update={"sha256": "0" * 64}), failed, other_slot, broken):
                for role in ("champion", "shadow"):
                    refused = await rule.put(422, NONE | chosen(**{role: wrong}))
                    assert refused["error"]["field"] == f"value.{role}"
            await rule.put(422, NONE | {"on_failure": "rule"})
            assert (await rule.put(200, chosen(good, good)))["sync_details"] == {"app": "synced", "pipe": None}
            assert [held.reason for held in app.state.models.values()] == [None]
            await rule.put(200, NONE)
            assert app.state.models == {}
            audits = await _policy_audits(owner)
            assert [(a["key"], a["after"]["champion"]) for a in audits] == [("model_ranking", good.model_dump()), ("model_ranking", None)]
            await owner.execute("REVOKE SELECT ON model_artifact FROM rag_app")
            await rule.put(503, chosen(good))
            await rule.put(200, NONE)  # 끄는 저장은 표가 없어도 됨
    asyncio.run(run())


def test_the_slot_table_and_the_settings_agree():
    assert {setting_key(slot) for slot in SLOTS} <= KEYS.keys()
