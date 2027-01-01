"""회사가 더한 직함(`input_pii_policy.person_titles`)을 정책 API 로 저장하면 떠 있는 앱 · 접수 · 워커가 다음 글부터 같이 쓰는지, 이 칸을 모르는 앱은 어떻게 되는지.

실제 PostgreSQL · 저장소 · `rag_app` · `rag_pipeline`. 이름은 지어낸 것이고, 이름만으로는 사람인지 알 수 없는 것을 씀.
"""
import asyncio
import json

import pytest
from integration_common import MIGRATIONS
from pydantic import create_model
from test_api_policy_settings import POLICIES_URL, _policy_audits
from test_api_rate_limits import isolated_db
from test_api_request_limits import ADMIN, Setting, running
from test_batch_import import CLEAR, batch, job_logs, tokenizer  # noqa: F401 (고정물)
from test_jobs_candidates import item, world  # noqa: F401 (고정물)
from test_upload_convert import on_site  # noqa: F401 (고정물)

from rag_api.settings.snapshot import load_app_snapshot
from rag_pipeline import salary_check
from rag_shared.policy.who import PolicyModel
from rag_shared.policy_settings import DEFAULTS, KEYS

PAY = "탁봄 매니저의 연봉은 5,200만 원이다."
HIDDEN = PAY.replace("5,200만 원", "●●●●●● ●")
UNDO, LATER_12, LATER_13 = (MIGRATIONS.parents[1] / "proposals" / "v2.4" / f"{name}.rollback.sql" for name in ("company-words", "pii-review", "pii-and-copy-ban"))
NONE = DEFAULTS["input_pii_policy"].model_dump(mode="json")
STORE_SQL = ("INSERT INTO system_setting (setting_key, setting_value) VALUES ('input_pii_policy', $1::jsonb)"
             " ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value, version = system_setting.version + 1")


def test_the_running_applications_use_the_saved_titles_for_the_next_text(monkeypatch):
    async def run():
        async with running(monkeypatch) as (owner, _, client, _):
            rule, saved = Setting(client, "input_pii_policy"), 0

            async def reason() -> str:
                """사유를 적는 저장 하나. 감사에 남은 글."""
                nonlocal saved
                r = await client.put(f"{POLICIES_URL}/document_terms", headers=ADMIN, json={"version": saved, "value": {"turn_on_after_grade_a": False}, "reason": PAY})
                saved = r.json()["version"]
                return (await _policy_audits(owner))[-1]["reason"]

            async def told() -> tuple[int, list[str]]:
                body = {"feedback_type": "error_report", "question": "출장비 기준은?", "comment": PAY}
                r = await client.post("/api/v1/feedback", headers={"x-actor": "employee_fin"}, json=body)
                return r.status_code, r.json()["warnings"]
            assert await reason() == PAY and await told() == (201, [])
            assert (await rule.put(200, NONE | {"person_titles": ["매니저"], "feedback": "protect"}))["sync_details"] == {"app": "synced", "pipe": "synced"}
            assert await reason() == HIDDEN and await told() == (201, ["WARN:PII_IN_REASON"])
            comments = [r[0] for r in await owner.fetch("SELECT comment FROM answer_feedback ORDER BY created_at")]
            assert comments == [PAY, HIDDEN]
            assert (await rule.put(200, NONE | {"person_titles": []}))["value"] == NONE  # 빈 목록은 저장도 응답도 하지 않음
            assert json.loads(await owner.fetchval("SELECT setting_value::text FROM system_setting WHERE setting_key = 'input_pii_policy'")) == NONE
            shown = (await client.get("/admin/v1/settings/policies", headers=ADMIN)).json()["items"]
            assert next(i for i in shown if i["key"] == "input_pii_policy")["value"] == NONE
            assert (await rule.put(422, NONE | {"person_titles": ["장"]}))["error"]["field"] == "value.person_titles.0"
    asyncio.run(run())


def test_the_worker_uses_the_titles_from_the_next_document(on_site):  # noqa: F811
    async def go(s):
        body = f"## 제1조(담당)\n\n{PAY}\n".encode()
        first = await s.accepted("a.md", body, "fin", security_level="B")
        await s.run()
        v = await s.version(first["doc_id"])
        assert v["convert_warnings"] == [] and PAY in v["raw_markdown"]
        await s.owner.execute(STORE_SQL, json.dumps({"person_titles": ["매니저"]}))
        found = [row async for row in salary_check.versions_with_pay(s.owner)]
        assert [(doc, what) for doc, _, _, what in found] == [(first["doc_id"], "급여가 남음")]
        second = await s.accepted("b.md", body, "fin", security_level="B")
        await s.run()
        v = await s.version(second["doc_id"])
        assert v["convert_warnings"] == ["WARN:SALARY_HIDDEN:1"] and PAY in v["raw_markdown"]
        assert (await s.version(first["doc_id"]))["convert_warnings"] == []  # 저장된 판은 다시 보지 않음
    on_site(go)


def test_an_application_that_does_not_know_the_added_items(monkeypatch, caplog):
    """돌고 있던 옛 앱은 이전 값으로 계속 돌고, 다시 띄우면 멈춤. 더한 항목(직함 · 질문 가리기)을 저장하지 않은 DB 에서는 그대로 뜸."""
    new = KEYS["input_pii_policy"]
    old = create_model("Old", __base__=PolicyModel, **{name: (tuple[str, ...], new.model_fields[name].default) for name in ("block_types", "mask_types")})

    async def run():
        async with isolated_db() as db:
            await db.owner.execute("INSERT INTO system_setting (setting_key, setting_value) VALUES ('active_packs', '{\"active_pack\": \"hr\", \"active_packs\": [\"base\", \"hr\"]}') ON CONFLICT DO NOTHING")
            await db.owner.execute(STORE_SQL, json.dumps(new().model_dump(mode="json")))  # 새 앱이 저장한 값, 직함 없음
            monkeypatch.setitem(KEYS, "input_pii_policy", old)
            runs = await load_app_snapshot(db.owner)
            for item in ({"person_titles": ["stored-title"]}, {"questions": "mask"}):
                await db.owner.execute(STORE_SQL, json.dumps(NONE | item))
                after = await load_app_snapshot(db.owner, current=runs)
                assert after is not runs and after.input_pii_policy is runs.input_pii_policy
                with pytest.raises(RuntimeError, match=r"system_setting\('input_pii_policy'\)"):
                    await load_app_snapshot(db.owner)

                before = await db.owner.fetch("SELECT setting_key, setting_value, version FROM system_setting ORDER BY 1")
                with pytest.raises(Exception, match="Undo 20261231_13 and 20261231_12 first"):
                    async with db.owner.transaction():
                        await db.owner.execute(UNDO.read_text(encoding="utf-8"))
                with pytest.raises(Exception, match="names person_titles or questions. Save it with an empty person_titles and questions off through the policy API first"):
                    async with db.owner.transaction():
                        await db.owner.execute(LATER_13.read_text(encoding="utf-8"))
                        await db.owner.execute(LATER_12.read_text(encoding="utf-8"))
                        await db.owner.execute(UNDO.read_text(encoding="utf-8"))
                assert await db.owner.fetch("SELECT setting_key, setting_value, version FROM system_setting ORDER BY 1") == before
            assert await db.owner.fetchval("SELECT to_regprocedure('fn_setting_is_words(jsonb)') IS NOT NULL")
            await db.owner.execute(STORE_SQL, json.dumps(new(person_titles=()).model_dump(mode="json")))
            async with db.owner.transaction():
                await db.owner.execute(LATER_13.read_text(encoding="utf-8"))
                await db.owner.execute(LATER_12.read_text(encoding="utf-8"))  # 뒤의 증분이 낱말의 검사를 씀
                await db.owner.execute(UNDO.read_text(encoding="utf-8"))
            assert (await load_app_snapshot(db.owner)).input_pii_policy.block_types == new().block_types
    asyncio.run(run())
    assert "stored-title" not in caplog.text


def test_a_person_with_the_title_is_not_offered_as_a_term(world):  # noqa: F811
    async def go(w):
        await w.doc("CAND-1", "비용은 탁봄 매니저에게 지출결의서로 낸다.")
        w.reply = lambda asked: [item("탁봄 매니저"), item("지출결의서")]
        await w.owner.execute(STORE_SQL, json.dumps({"person_titles": ["매니저"]}))
        got = await w.run()
        assert (got.done, got.dropped) == (1, {"personal": 1}) and await w.targets() == ["지출결의서"]
    world(go)


@pytest.mark.parametrize("batch", ["folder"], indirect=True)
def test_a_moved_document_is_held_and_hidden_with_the_titles(batch):  # noqa: F811
    """직함을 모르면 사람이 보이지 않아 분명한 문서로 게시됨."""
    text = CLEAR + f"\n{PAY}\n"

    async def go(b):
        b.put("개발팀/앞.md", text)
        assert (await b.apply())["개발팀/앞.md"][0] == "게시"
        await b.owner.execute(STORE_SQL, json.dumps({"person_titles": ["매니저"]}))
        b.put("개발팀/뒤.md", text.replace("배포 절차를 정한다", "배포 절차와 차례를 정한다"))
        assert (await b.apply())["개발팀/뒤.md"][0] == "보류"
        shown = {d["review_reason"]: d["version_status"] for d in await b.documents()}
        assert shown == {None: "active", "manual_review": "pending_review"}
    batch(go)
