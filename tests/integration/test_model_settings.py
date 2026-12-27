"""모델을 고르는 설정을 정책 API 로 저장: 표에 있고 관문을 지난 그 자리의 판만."""
import asyncio
import json

import asyncpg
import pytest
from integration_common import keep_process_dictionary  # noqa: F401 (저절로 도는 fixture)
from test_api_policy_settings import _policy_audits
from test_api_request_limits import Setting, running
from trial_model import INSERT, NAMES, chosen, model_text, open_slot, ref, register

from rag_shared.models.slots import SLOTS, setting_key
from rag_shared.policy_settings import DEFAULTS, KEYS

NONE = chosen()


def test_only_a_registered_version_that_passed_can_be_chosen(monkeypatch):
    async def run():
        async with running(monkeypatch) as (owner, app, client, _):
            text = model_text(app.state.cfg.embed_model)
            product = await register(owner, text, 5)
            await Setting(client, "model_ranking").put(422, chosen(product))  # 제품: 코드에 붙인 특징이 없음
            open_slot(monkeypatch)
            good = await register(owner, text)
            failed = await register(owner, text, 2, passed=False)
            other_slot = await register(owner, text, 3, slot="secret_test")
            broken = await register(owner, '{"slot": "ranking"}', 4)
            other_features = await register(owner, model_text(app.state.cfg.embed_model, features=NAMES[::-1]), 6)
            rule = Setting(client, "model_ranking")
            for wrong in (ref(text, 9), good.model_copy(update={"sha256": "0" * 64}), failed, other_slot, broken, other_features):
                for role in ("champion", "shadow"):
                    refused = await rule.put(422, NONE | chosen(**{role: wrong}))
                    assert refused["error"]["field"] == f"value.{role}"
            await rule.put(422, NONE | {"on_failure": "rule"})
            saved = await rule.put(200, chosen(good, good))
            assert saved["sync_details"] == {"app": "synced", "pipe": None} and "warnings" not in saved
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


def test_the_admin_hears_that_the_rule_answers_when_saving(monkeypatch):
    """모델을 고르는 저장에서도, 찾는 값을 바꿔 모델이 못 쓰게 된 저장에서도."""
    open_slot(monkeypatch)

    async def run():
        async with running(monkeypatch) as (owner, app, client, _):
            await Setting(client, "model_gate").put(200, DEFAULTS["model_gate"].model_dump(mode="json"))
            elsewhere = await register(owner, model_text("다른 임베딩"))
            model, tuning = Setting(client, "model_ranking"), Setting(client, "search_tuning")
            assert (await model.put(200, chosen(elsewhere)))["warnings"] == ["WARN:MODEL_NOT_USED:model_ranking:champion:embedding"]
            await model.put(200, chosen(shadow=await register(owner, model_text(app.state.cfg.embed_model), 2)))
            value = DEFAULTS["search_tuning"].model_dump(mode="json")
            assert "warnings" not in await tuning.put(200, value | {"min_ms": 300})
            assert (await tuning.put(200, value | {"fusion": value["fusion"] | {"rrf_k": 30}}))["warnings"] == ["WARN:MODEL_NOT_USED:model_ranking:shadow:tuning"]
            await model.put(200, NONE)
            assert "warnings" not in await tuning.put(200, value | {"fusion": value["fusion"] | {"rrf_k": 31}})
    asyncio.run(run())


def test_a_row_without_the_checks_of_the_gate_cannot_be_put_in(monkeypatch):
    async def run():
        async with running(monkeypatch) as (owner, app, client, _):
            for gate in ({"passed": True}, {"passed": True, "checks": []}, {"passed": True, "checks": [{"name": "leaks", "ok": True}, {"name": "recall", "ok": False}]}, {"passed": True, "checks": [{"name": "leaks"}]}, {"passed": True, "checks": ["ok"]},
                         {"passed": True, "checks": [{"ok": "아니오"}]}, {"passed": True, "checks": [{"ok": 0}]}, {"passed": True, "checks": [{"ok": None}]}, {"passed": True, "checks": {"ok": True}}):
                with pytest.raises(asyncpg.CheckViolationError, match="chk_model_artifact_gate"):
                    await owner.execute(INSERT, "ranking", 1, "inline", "{}", ref("{}").sha256, "0" * 32, json.dumps(gate))
    asyncio.run(run())
