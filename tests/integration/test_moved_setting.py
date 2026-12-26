"""이름과 모양을 바꾼 설정(`document_workflow_policy` → `upload_review_permissions`): 옛 행만 있는 회사의 APP · 접수 앱 · 워커,
첫 저장, 앞 판으로 되돌렸다가 다시 올리기. 실제 계정 · 실제 앱 기동으로 본다.
"""
import asyncio
import json
import logging
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from integration_common import drop_setting_checks
from old_workflow_policy import DEFAULT_WORKFLOW_POLICY, read_old
from test_api_policy_settings import POLICIES_URL, UI_URL, _memory_store, _policy_audits, _put_setting, _resolver
from test_api_rate_limits import http, isolated_db, role_pool
from test_api_settings import ADMIN_ID, SYNC_TOKEN, _base_app_env, _base_pipe_env, _seed_base

from rag_api import main as api_main
from rag_api.settings.pipe_sync import PipeSyncClient
from rag_pipeline import main as pipe_main
from rag_pipeline.worker import Worker
from rag_api.settings.snapshot import reload_app_snapshot
from rag_pipeline.settings_snapshot import reload_pipe_snapshot
from rag_shared.policy_settings import DEFAULTS, NOT_READ_YET

KEY, OLD_KEY = "upload_review_permissions", "document_workflow_policy"
ADMIN = {"x-actor": "admin"}
UPLOAD = "/admin/v1/ingestion/uploads"


def company() -> dict:
    """회사가 옛 모양으로 저장해 둔 값: 직원은 전 부서에 새 문서만, 부서 관리자는 못 올림, 대기 판은 덮어씀."""
    raw = DEFAULT_WORKFLOW_POLICY.model_dump(mode="json")
    raw["upload"] |= {"non_admin_own_dept_only": False, "block_overwrite_pending_review": False}
    raw["upload"]["roles"]["DEPT_MANAGER"] = {"enabled": False}
    raw["upload"]["roles"]["EMPLOYEE"]["allowed_modes"] = ["new"]
    return raw


def markdown(doc_id: str, dept: str) -> bytes:
    return (f'---\ndoc_id: {doc_id}\ntitle: "옮긴 설정"\ndoc_type: ojt_guide\nsource_tier: 1\nknowledge_pack: it_service\ndept_owner: {dept}\n'
            'allowed_depts: [ALL_EMP]\nsecurity_level: C\neffective_from: "2026-12-10"\n---\n# 본문\n\n글\n').encode()


@asynccontextmanager
async def app_running(db, monkeypatch, auth=None):
    for k, v in _base_app_env(db.dsn("rag_app")).items():
        monkeypatch.setenv(k, v)
    app = api_main.create_app(auth_resolver=auth or _resolver())
    async with app.router.lifespan_context(app), http(app) as client:
        yield app, client


@asynccontextmanager
async def pipe_running(db, monkeypatch, auth=None):
    for k, v in _base_pipe_env(db.dsn("rag_pipeline")).items():
        monkeypatch.setenv(k, v)
    pipe = pipe_main.create_app(auth_resolver=auth or _resolver())
    with patch.object(pipe_main, "build_original_store", side_effect=_memory_store):
        async with pipe.router.lifespan_context(pipe), httpx.AsyncClient(base_url="https://pipe.internal", transport=httpx.ASGITransport(app=pipe)) as client:
            yield pipe, client


async def screen(client, actor: str) -> dict:
    return (await client.get(UI_URL, headers={"x-actor": actor})).json()["workflow_capabilities"]


async def item(client) -> dict:
    listed = (await client.get(POLICIES_URL, headers=ADMIN)).json()["items"]
    assert OLD_KEY not in [i["key"] for i in listed] and len(listed) == 15
    return next(i for i in listed if i["key"] == KEY)


async def worker_policy(db):
    async with role_pool(db, "rag_pipeline", max_size=1) as pool, pool.acquire() as conn:
        return await Worker(pool=None, original_store=None, embedder=None, tok=None)._upload_review_policy(conn, SimpleNamespace(trace_id="t"))


def test_a_company_with_only_the_old_row_keeps_its_rules_until_it_saves_the_new_one(monkeypatch):
    async def run():
        async with isolated_db() as db:
            await _seed_base(db.owner)
            await _put_setting(db.owner, OLD_KEY, json.dumps(company()))
            converted = read_old(company())
            async with app_running(db, monkeypatch) as (app, client), pipe_running(db, monkeypatch) as (pipe, intake):
                app.state.pipe_sync_client = PipeSyncClient(intake, token=SYNC_TOKEN, timeout_s=1.0)

                async def uploaded(actor: str, doc_id: str, dept: str, mode: str = "new") -> int:
                    r = await intake.post(UPLOAD, data={"mode": mode, "doc_id": doc_id}, files={"file": ("a.md", markdown(doc_id, dept), "text/markdown")}, headers={"x-actor": actor})
                    return r.status_code
                # 셋 다 옛 규칙대로
                assert app.state.settings_snapshot.upload_review_permissions == pipe.state.settings_snapshot.upload_review_permissions == converted == await worker_policy(db)
                assert ((await screen(client, "employee_fin"))["allowed_modes"], (await screen(client, "dept_manager_fin"))["can_upload"]) == (["new"], False)
                assert (await uploaded("employee_fin", "IT-ENG-951", "ENG"), await uploaded("dept_manager_fin", "IT-FIN-952", "FIN")) == (202, 403)
                assert await uploaded("employee_fin", "PACK-IT", "FIN", "new_version") == 403
                assert await item(client) == {"key": KEY, "value": converted.model_dump(mode="json"), "version": 0, "is_default": False, "is_valid": True, "applied_version": 0}

                # 옛 키는 얼림: 새 이름을 알려 주고 아무것도 안 바꿈
                r = await client.put(f"{POLICIES_URL}/{OLD_KEY}", headers=ADMIN, json={"version": 1, "value": company(), "reason": "옛 이름으로"})
                assert (r.status_code, r.json()["error"]["code"], r.json()["error"]["detail"]) == (409, "CONFLICT", {"reason": "SETTING_MOVED", "moved_to": KEY})
                assert await _policy_audits(db.owner) == []

                # 첫 저장: 감사의 앞 값은 그때까지 쓰던 규칙이고, 셋 다 새 행을 봄
                new = DEFAULTS[KEY].model_dump(mode="json")
                r = await client.put(f"{POLICIES_URL}/{KEY}", headers=ADMIN, json={"version": 0, "value": new, "reason": "새 규칙"})
                assert (r.status_code, r.json()["version"], r.json()["sync_details"]) == (200, 1, {"app": "synced", "pipe": "synced"}), r.text
                [saved] = await _policy_audits(db.owner)
                assert (saved["actor"], saved["key"], saved["before_version"], saved["before"], saved["after"]) == (ADMIN_ID, KEY, 0, converted.model_dump(mode="json"), new)
                assert await worker_policy(db) == pipe.state.settings_snapshot.upload_review_permissions == DEFAULTS[KEY]
                assert await uploaded("employee_fin", "IT-ENG-953", "ENG") == 403
                assert (await item(client))["version"] == (await item(client))["applied_version"] == 1

    asyncio.run(run())


def test_a_wrong_old_row_stops_the_apps_only_while_it_is_the_one_in_use(monkeypatch):
    async def run():
        async with isolated_db() as db:
            await _seed_base(db.owner)
            await drop_setting_checks(db.owner, OLD_KEY)
            await _put_setting(db.owner, OLD_KEY, '{"upload": {}}')
            for running in (app_running, pipe_running):
                with pytest.raises(RuntimeError, match=r"system_setting\('document_workflow_policy'\)"):
                    async with running(db, monkeypatch):
                        pass
            await _put_setting(db.owner, KEY, DEFAULTS[KEY].model_dump_json())
            async with app_running(db, monkeypatch) as (app, _), pipe_running(db, monkeypatch) as (pipe, _):
                assert app.state.settings_snapshot.upload_review_permissions == pipe.state.settings_snapshot.upload_review_permissions == DEFAULTS[KEY]

    asyncio.run(run())


def test_the_app_says_at_startup_that_the_old_name_was_changed_later(monkeypatch, caplog):
    """새 규칙을 저장한 뒤 앞 판으로 되돌려 옛 이름으로 좁히고 다시 올리면, 좁힌 것은 듣지 않음: 뜰 때 운영 로그 한 줄로 알림."""
    async def run():
        async with isolated_db() as db:
            await _seed_base(db.owner)
            await _put_setting(db.owner, OLD_KEY, json.dumps(company()))

            async def said() -> list:
                caplog.clear()
                with caplog.at_level(logging.WARNING):
                    async with app_running(db, monkeypatch) as (_, client):
                        await _put_setting(db.owner, "ontology_policy", "{}")
                        await asyncio.sleep(0.25)  # 다른 설정이 바뀌어 다시 읽어도(주기 0.1초) 되풀이해 적지 않음
                        assert (await screen(client, "employee_fin"))["can_upload"] is True
                return [r for r in caplog.records if getattr(r, "event", None) == "settings.moved_key_changed_later"]
            assert await said() == []  # 새 행이 없음
            await _put_setting(db.owner, KEY, DEFAULTS[KEY].model_dump_json())
            assert await said() == []  # 새 행이 나중
            narrowed = company()
            narrowed["upload"]["roles"]["EMPLOYEE"] = {"enabled": False}
            await _put_setting(db.owner, OLD_KEY, json.dumps(narrowed))  # 앞 판의 APP 에서 급히 끔
            [line] = await said()
            assert (line.key, line.version) == (KEY, 1) and "document_workflow_policy(판 2)" in line.getMessage() and "EMPLOYEE" not in line.getMessage()
            assert not hasattr(line, "user_id") and str(ADMIN_ID) not in line.getMessage()
            await _put_setting(db.owner, KEY, DEFAULTS[KEY].model_dump_json())  # 옮겨 적으면 그침
            assert await said() == []

    asyncio.run(run())


def test_the_first_save_repairs_an_old_row_that_turned_wrong_while_running(monkeypatch):
    """도는 중에 DB 를 직접 고쳐 틀려진 옛 값: 쓰던 규칙을 그대로 쓰고 목록에 틀렸다고 알리며, 새 이름의 첫 저장이 되고 감사의 앞 값에는 저장돼 있던 글이 남음."""
    async def run():
        async with isolated_db() as db:
            await _seed_base(db.owner)
            await drop_setting_checks(db.owner, OLD_KEY)
            await _put_setting(db.owner, OLD_KEY, json.dumps(company()))
            async with app_running(db, monkeypatch) as (app, client):
                wrong = {"upload": {"roles": "모두"}}
                await _put_setting(db.owner, OLD_KEY, json.dumps(wrong))
                await asyncio.sleep(0.35)
                seen = await item(client)
                assert (seen["is_valid"], seen["version"], seen["is_default"], seen["value"]) == (False, 0, False, read_old(company()).model_dump(mode="json"))
                r = await client.put(f"{POLICIES_URL}/{KEY}", headers=ADMIN, json={"version": 0, "value": DEFAULTS[KEY].model_dump(mode="json"), "reason": "고침"})
                assert (r.status_code, r.json()["version"]) == (200, 1), r.text
                [saved] = await _policy_audits(db.owner)
                assert (saved["before_version"], saved["before"]) == (0, wrong)
                assert (await item(client))["is_valid"] is True and app.state.settings_snapshot.upload_review_permissions == DEFAULTS[KEY]

    asyncio.run(run())


@pytest.mark.parametrize("key", NOT_READ_YET)
def test_the_apps_do_not_start_when_the_database_has_a_view_rule_they_cannot_read(monkeypatch, caplog, key):
    """더 새 판에서 문서 보기를 좁혀 저장한 뒤 이 판으로 되돌리면, 기본값대로 다시 넓어지지 않게 멈춤. 값은 보지 않음."""
    async def run():
        async with isolated_db() as db:
            await _seed_base(db.owner)
            await drop_setting_checks(db.owner, key)
            async with app_running(db, monkeypatch) as (app, _), pipe_running(db, monkeypatch) as (pipe, _):  # 돌고 있는 앱은 새로 읽어도 멈추지 않음
                await _put_setting(db.owner, key, "{}")
                await _put_setting(db.owner, OLD_KEY, json.dumps(company()))
                async with role_pool(db, "rag_app") as pool, role_pool(db, "rag_pipeline") as pipe_pool, pool.acquire() as conn, pipe_pool.acquire() as pipe_conn:
                    assert (await reload_app_snapshot(app, conn)).upload_review_permissions == read_old(company())
                    assert (await reload_pipe_snapshot(pipe, pipe_conn)).upload_review_permissions == read_old(company())
            for running in (app_running, pipe_running):
                caplog.clear()
                with pytest.raises(RuntimeError, match=key):
                    async with running(db, monkeypatch):
                        pass
                [said] = [r for r in caplog.records if getattr(r, "event", None) == "settings.unread_view_rules"]
                assert said.key == key and "더 새 판의 앱을 올릴 것" in said.getMessage()
            assert await worker_policy(db) == read_old(company())  # 워커는 문서를 볼 수 있는지 정하지 않음
            await db.owner.execute("DELETE FROM system_setting WHERE setting_key = $1", key)
            async with app_running(db, monkeypatch), pipe_running(db, monkeypatch):
                pass

    asyncio.run(run())


def test_a_key_that_does_not_decide_who_views_documents_does_not_stop_the_apps(monkeypatch):
    async def run():
        async with isolated_db() as db:
            await _seed_base(db.owner)
            await _put_setting(db.owner, "some_later_key", "{}")
            async with app_running(db, monkeypatch), pipe_running(db, monkeypatch):
                pass

    asyncio.run(run())
