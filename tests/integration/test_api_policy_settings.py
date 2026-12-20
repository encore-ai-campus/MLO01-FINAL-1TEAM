"""정책 설정 키 실권한 통합 시험(정책 설정화 계획 0.2 · 5절 2 · 3).

실제 PostgreSQL + `rag_app` · `rag_pipeline` 권한으로: DB 에 직접 넣은 틀린 값은 기동 거부(키 이름), 실행 중 바꾼 값은
`SETTINGS_REFRESH_S`(시험 0.1s) 안 다음 요청부터 APP · PIPE 앱이 씀, 실행 중 틀린 값은 그 키만 이전 값 + `settings.refresh_failed`
이고 활성 팩 갱신은 계속.
"""
import asyncio
import json
import logging
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from integration_common import INCREMENTS, MIGRATIONS, apply_increment
from test_api_rate_limits import http, isolated_db, role_pool
from test_api_settings import _actor_ctx, _base_app_env, _base_pipe_env, _seed_base

from rag_api import main as api_main
from rag_pipeline import main as pipe_main
from rag_shared.db_contract_v24 import FEATURES
from rag_shared.workflow_policy import DEFAULT_WORKFLOW_POLICY

UI_URL = "/api/v1/ui/context"
OBJECT_STORE = SimpleNamespace(get_bucket_versioning=lambda **_: {"Status": "Enabled"})


def _employee_upload_off() -> str:
    raw = DEFAULT_WORKFLOW_POLICY.model_dump(mode="json")
    raw["upload"]["roles"]["EMPLOYEE"] = {"enabled": False}
    return json.dumps(raw)


async def _put_setting(owner, key: str, value: str) -> None:
    await owner.execute(
        "INSERT INTO system_setting (setting_key, setting_value) VALUES ($1, $2::jsonb)"
        " ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value,"
        " version = system_setting.version + 1", key, value)


def _resolver():
    async def resolver(request):
        return _actor_ctx(request.headers.get("x-actor", "admin"), request.app.state.settings_snapshot.active_pack)
    return resolver


def test_wrong_value_put_in_db_stops_app_and_pipe_startup_by_key(monkeypatch):
    async def run():
        async with isolated_db() as db:
            await _seed_base(db.owner)
            await _put_setting(db.owner, "admin_features", '{"audit_logs": {"roles": ["DEPT_MANAGER"]}}')
            for k, v in _base_app_env(db.dsn("rag_app")).items():
                monkeypatch.setenv(k, v)
            app = api_main.create_app()
            with pytest.raises(RuntimeError, match=r"system_setting\('admin_features'\)"):
                async with app.router.lifespan_context(app):
                    pass
            await _put_setting(db.owner, "input_pii_policy", '{"mask_types": ["phone_number"]}')
            for k, v in _base_pipe_env(db.dsn("rag_pipeline")).items():
                monkeypatch.setenv(k, v)
            pipe = pipe_main.create_app()
            with patch.object(pipe_main.boto3, "client", return_value=OBJECT_STORE), \
                    pytest.raises(RuntimeError, match=r"system_setting\('input_pii_policy'\)"):
                async with pipe.router.lifespan_context(pipe):
                    pass

    asyncio.run(run())


def test_changes_reach_app_and_pipe_on_next_request_and_a_wrong_key_stays_isolated(monkeypatch, caplog):
    async def run():
        async with isolated_db() as db:
            owner = db.owner
            await _seed_base(owner)
            for k, v in _base_app_env(db.dsn("rag_app")).items():
                monkeypatch.setenv(k, v)
            app = api_main.create_app(auth_resolver=_resolver())
            async with app.router.lifespan_context(app), http(app) as client:
                for k, v in _base_pipe_env(db.dsn("rag_pipeline")).items():
                    monkeypatch.setenv(k, v)
                pipe = pipe_main.create_app()
                with patch.object(pipe_main.boto3, "client", return_value=OBJECT_STORE):
                    async with pipe.router.lifespan_context(pipe):
                        before = await client.get(UI_URL, headers={"x-actor": "employee_fin"})
                        assert before.json()["workflow_capabilities"]["can_upload"] is True
                        assert pipe.state.settings_snapshot.document_workflow_policy == DEFAULT_WORKFLOW_POLICY

                        # 1. 재시작 없이 다음 요청부터(0.1s 주기): APP 화면 권한 · PIPE 스냅샷
                        await _put_setting(owner, "document_workflow_policy", _employee_upload_off())
                        await asyncio.sleep(0.35)
                        after = await client.get(UI_URL, headers={"x-actor": "employee_fin"})
                        assert after.json()["workflow_capabilities"]["can_upload"] is False
                        assert pipe.state.settings_snapshot.document_workflow_policy.upload.roles["EMPLOYEE"].enabled is False

                        # 2. 실행 중 틀린 값: 그 키만 이전 값, 같은 주기의 활성 팩 · 다른 키 갱신은 계속
                        good_features = app.state.settings_snapshot.admin_features
                        with caplog.at_level(logging.WARNING):
                            await _put_setting(owner, "admin_features", '{"ontology": {"roles": ["DEPT_MANAGER"]}}')
                            await _put_setting(owner, "input_pii_policy", '{"mask_types": []}')
                            await _put_setting(owner, "ontology_policy", '{"create_defaults": {"term_type": "form"}}')
                            await owner.execute(
                                "UPDATE system_setting SET setting_value = '{\"active_pack\": \"ecommerce\","
                                " \"active_packs\": [\"base\", \"ecommerce\"]}'::jsonb, version = version + 1"
                                " WHERE setting_key = 'active_packs'")
                            await asyncio.sleep(0.35)
                        snap, pipe_snap = app.state.settings_snapshot, pipe.state.settings_snapshot
                        assert snap.active_pack == pipe_snap.active_pack == "ecommerce"
                        assert snap.admin_features is good_features
                        assert snap.ontology_policy.create_defaults.term_type == "form"
                        assert snap.input_pii_policy == pipe_snap.input_pii_policy
                        failed = {(r.key, r.version) for r in caplog.records
                                  if getattr(r, "event", None) == "settings.refresh_failed" and hasattr(r, "key")}
                        assert failed == {("admin_features", 1), ("input_pii_policy", 1)}
                        assert all(not hasattr(r, "user_id") for r in caplog.records)

    asyncio.run(run())


async def _restore_guard_without_increment(owner) -> None:
    """증분 20261220_02 전 DB 흉내: 20261208_04 의 가드 본문으로 되돌림(소유자 역할로, apply_increment 와 같은 꼴)."""
    owner_role = await owner.fetchval("SELECT pg_get_userbyid(proowner) FROM pg_catalog.pg_proc"
                                      " WHERE oid = 'public.fn_guard_pipeline_intake_link()'::regprocedure")
    async with owner.transaction():
        await owner.execute(f'SET LOCAL ROLE "{owner_role}"')
        await owner.execute((MIGRATIONS / "20261208_04_pipeline_intake_audit.sql").read_text(encoding="utf-8"))


def test_pipe_guard_check_accepts_the_old_and_new_audit_guard_only():
    async def run():
        async with isolated_db() as db, role_pool(db, "rag_pipeline", max_size=1) as pool:
            check = FEATURES["pipe-guards"]["rag_pipeline"]
            assert await db.owner.fetchval(INCREMENTS["20261220_02_audit_policy_ojt_actions"])
            assert await pool.fetchval(check) is True  # 새 본문(증분 뒤)
            await _restore_guard_without_increment(db.owner)
            assert not await db.owner.fetchval(INCREMENTS["20261220_02_audit_policy_ojt_actions"])
            assert await pool.fetchval(check) is True  # 옛 본문(증분 전)
            body = (MIGRATIONS / "20261220_02_audit_policy_ojt_actions.sql").read_text(encoding="utf-8")
            await apply_increment(db.owner, "20261220_02_audit_policy_ojt_actions")
            assert await pool.fetchval(check) is True
            owner_role = await db.owner.fetchval("SELECT pg_get_userbyid(proowner) FROM pg_catalog.pg_proc"
                                                 " WHERE oid = 'public.v21_guard_audit_action()'::regprocedure")
            async with db.owner.transaction():  # 검토하지 않은 본문(액션 하나 더)은 거부
                await db.owner.execute(f'SET LOCAL ROLE "{owner_role}"')
                await db.owner.execute(body.replace("'ojt_update')", "'ojt_update','review_x')"))
            assert await pool.fetchval(check) is False

    asyncio.run(run())
