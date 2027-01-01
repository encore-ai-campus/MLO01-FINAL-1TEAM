"""정책 설정 키 실권한 통합 시험(정책 설정화 계획 0.2 · 5절 2 · 3).

실제 PostgreSQL + `rag_app` · `rag_pipeline` 권한으로: DB 에 직접 넣은 틀린 값은 기동 거부(키 이름), 실행 중 바꾼 값은
`SETTINGS_REFRESH_S`(시험 0.1s) 안 다음 요청부터 APP · PIPE 앱이 씀, 실행 중 틀린 값은 그 키만 이전 값 + `settings.refresh_failed`
이고 활성 팩 갱신은 계속.
"""
import asyncio
import json
import logging
from unittest.mock import patch

import httpx
import pytest
from integration_common import INCREMENTS, MIGRATIONS, apply_increment, drop_setting_checks
from old_workflow_policy import DEFAULT_WORKFLOW_POLICY, read_old
from storage_fakes import MemoryOriginalStore
from test_api_rate_limits import http, isolated_db, role_pool
from test_api_settings import ADMIN_ID, SYNC_TOKEN, _actor_ctx, _base_app_env, _base_pipe_env, _seed_base

from rag_api import main as api_main
from rag_api.settings.pipe_sync import PipeSyncClient
from rag_pipeline import main as pipe_main
from rag_pipeline import settings_snapshot as pipe_snapshot
from rag_shared.db_contract_v24 import FEATURES
from rag_shared.policy_settings import DEFAULTS, KEYS
from rag_shared.policy_settings.upload_review_permissions import DEFAULT_UPLOAD_REVIEW_PERMISSIONS

UI_URL = "/api/v1/ui/context"


def _memory_store(cfg, **_):
    return MemoryOriginalStore(cfg.raw_bucket)


def _employee_upload_off() -> str:
    raw = DEFAULT_WORKFLOW_POLICY.model_dump(mode="json")
    raw["upload"]["roles"]["EMPLOYEE"] = {"enabled": False}
    return read_old(raw).model_dump_json()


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
            # 틀린 값을 DB 에 직접 넣음(증분 20261223_02 전 DB 흉내)
            await drop_setting_checks(db.owner, "feature_permissions", "input_pii_policy")
            await _put_setting(db.owner, "feature_permissions", '{"rules": [{"who": {"roles": ["DEPT_MANAGER"]}, "scope": "own_dept", "actions": ["view_audit"]}]}')
            for k, v in _base_app_env(db.dsn("rag_app")).items():
                monkeypatch.setenv(k, v)
            app = api_main.create_app()
            with pytest.raises(RuntimeError, match=r"system_setting\('feature_permissions'\)"):
                async with app.router.lifespan_context(app):
                    pass
            await _put_setting(db.owner, "input_pii_policy", '{"mask_types": ["phone_number"]}')
            for k, v in _base_pipe_env(db.dsn("rag_pipeline")).items():
                monkeypatch.setenv(k, v)
            pipe = pipe_main.create_app()
            with patch.object(pipe_main, "build_original_store", side_effect=_memory_store), \
                    pytest.raises(RuntimeError, match=r"system_setting\('input_pii_policy'\)"):
                async with pipe.router.lifespan_context(pipe):
                    pass

    asyncio.run(run())


def test_changes_reach_app_and_pipe_on_next_request_and_a_wrong_key_stays_isolated(monkeypatch, caplog):
    async def run():
        async with isolated_db() as db:
            owner = db.owner
            await _seed_base(owner)
            # 실행 중 틀린 값을 DB 에 직접 넣음(증분 20261223_02 전 DB 흉내)
            await drop_setting_checks(owner, "feature_permissions", "input_pii_policy")
            for k, v in _base_app_env(db.dsn("rag_app")).items():
                monkeypatch.setenv(k, v)
            app = api_main.create_app(auth_resolver=_resolver())
            async with app.router.lifespan_context(app), http(app) as client:
                for k, v in _base_pipe_env(db.dsn("rag_pipeline")).items():
                    monkeypatch.setenv(k, v)
                pipe = pipe_main.create_app()
                with patch.object(pipe_main, "build_original_store", side_effect=_memory_store):
                    async with pipe.router.lifespan_context(pipe):
                        before = await client.get(UI_URL, headers={"x-actor": "employee_fin"})
                        assert before.json()["workflow_capabilities"]["can_upload"] is True
                        assert pipe.state.settings_snapshot.upload_review_permissions == DEFAULT_UPLOAD_REVIEW_PERMISSIONS

                        # 1. 재시작 없이 다음 요청부터(0.1s 주기): APP 화면 권한 · PIPE 스냅샷
                        await _put_setting(owner, "upload_review_permissions", _employee_upload_off())
                        await asyncio.sleep(0.35)
                        after = await client.get(UI_URL, headers={"x-actor": "employee_fin"})
                        assert after.json()["workflow_capabilities"]["can_upload"] is False
                        assert not [r for r in pipe.state.settings_snapshot.upload_review_permissions.rules if "EMPLOYEE" in r.who.roles]

                        # 2. 실행 중 틀린 값: 그 키만 이전 값, 같은 주기의 활성 팩 · 다른 키 갱신은 계속
                        good_features = app.state.settings_snapshot.feature_permissions
                        with caplog.at_level(logging.WARNING):
                            await _put_setting(owner, "feature_permissions", '{"rules": [{"who": {"roles": ["DEPT_MANAGER"]}, "scope": "own_dept", "actions": ["view_audit"]}]}')
                            await _put_setting(owner, "input_pii_policy", '{"mask_types": []}')
                            await _put_setting(owner, "ontology_policy", '{"create_defaults": {"term_type": "form"}}')
                            await owner.execute(
                                "UPDATE system_setting SET setting_value = '{\"active_pack\": \"ecommerce\","
                                " \"active_packs\": [\"base\", \"ecommerce\"]}'::jsonb, version = version + 1"
                                " WHERE setting_key = 'active_packs'")
                            await asyncio.sleep(0.35)
                        snap, pipe_snap = app.state.settings_snapshot, pipe.state.settings_snapshot
                        assert snap.active_pack == pipe_snap.active_pack == "ecommerce"
                        assert snap.feature_permissions is good_features
                        assert snap.ontology_policy.create_defaults.term_type == "form"
                        assert snap.input_pii_policy == pipe_snap.input_pii_policy
                        failed = {(r.key, r.version) for r in caplog.records
                                  if getattr(r, "event", None) == "settings.refresh_failed" and hasattr(r, "key")}
                        assert failed == {("feature_permissions", 1), ("input_pii_policy", 1)}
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
                await db.owner.execute(body.replace("'golden_export')", "'golden_export','review_x')"))
            assert await pool.fetchval(check) is False

    asyncio.run(run())


POLICIES_URL = "/admin/v1/settings/policies"


async def _policy_audits(owner) -> list[dict]:
    rows = await owner.fetch("SELECT actor_user_id, detail_json::text AS d FROM auth_audit_log"
                             " WHERE action = 'policy_update' ORDER BY created_at, log_id")
    return [{"actor": r["actor_user_id"], **json.loads(r["d"])} for r in rows]


def test_policy_admin_api_versions_audit_and_pipe_sync(monkeypatch, caplog):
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
                with patch.object(pipe_main, "build_original_store", side_effect=_memory_store):
                    async with pipe.router.lifespan_context(pipe), httpx.AsyncClient(
                            base_url="https://pipe.internal", transport=httpx.ASGITransport(app=pipe)) as pipe_http:
                        app.state.pipe_sync_client = PipeSyncClient(pipe_http, token=SYNC_TOKEN, timeout_s=1.0)
                        await _check_policy_api(owner, app, pipe, client, caplog)

    asyncio.run(run())


async def _check_policy_api(owner, app, pipe, client, caplog):
    admin = {"x-actor": "admin"}
    chief = {"x-actor": "company_admin"}
    # 조회: ADMIN 만, 등록부 키 순서, 행 없으면 판 0 · 기본값
    for actor in ("dept_manager_fin", "employee_fin"):
        for r in (await client.get(POLICIES_URL, headers={"x-actor": actor}),
                  await client.put(f"{POLICIES_URL}/ontology_policy", headers={"x-actor": actor},
                                   json={"version": 0, "value": {}, "reason": "변경"})):
            assert (r.status_code, r.json()["error"]["code"]) == (403, "ROLE_REQUIRED")
    listed = (await client.get(POLICIES_URL, headers=chief)).json()["items"]
    assert [i["key"] for i in listed] == list(KEYS)
    assert {i["key"]: i["value"] for i in listed if i["version"] or not i["is_default"]} == {"pack_gate_mode": {"enforce": False}}  # 증분이 심은 줄(판 1). 나머지는 판 0 · 기본값
    assert listed[0]["value"] == DEFAULT_UPLOAD_REVIEW_PERMISSIONS.model_dump(mode="json")
    admin_keys = [i["key"] for i in (await client.get(POLICIES_URL, headers=admin)).json()["items"]]
    assert admin_keys == [k for k in KEYS if k != "roles" and not k.endswith("_permissions")]

    # 받지 않는 키 404, 넣을 수 없는 값 422(틀린 자리), 판이 다르면 409
    for key in ("active_packs", "public_ojt_questions", "nope"):
        r = await client.put(f"{POLICIES_URL}/{key}", headers=admin, json={"version": 0, "value": {}, "reason": "변경"})
        assert (r.status_code, r.json()["error"]["code"]) == (404, "NOT_FOUND")
    for key, value in (*(("feature_permissions", {"rules": [{"who": {"roles": [role]}, "scope": scope, "actions": ["view_audit"]}]})
                         for role, scope in (("DEPT_MANAGER", "own_dept"), ("COMPANY_ADMIN", "all"), ("AUDITOR", "all"))),  # 부서가 없는 일, 적지 않는 역할, 만들지 않은 역할
                       ("input_pii_policy", {"mask_types": ["phone_number", "salary", "card_number"]}), ("anomaly_rules", {"keep_days": 90})):
        r = await client.put(f"{POLICIES_URL}/{key}", headers=chief if key == "feature_permissions" else admin, json={"version": 0, "value": value, "reason": "변경"})
        assert (r.status_code, r.json()["error"]["code"]) == (422, "VALIDATION_FAILED"), r.text
        assert r.json()["error"]["field"].startswith("value")
    r = await client.put(f"{POLICIES_URL}/ontology_policy", headers=admin, json={"version": 1, "value": {}, "reason": "변경"})
    assert (r.status_code, r.json()["error"]["detail"]["reason"]) == (409, "VERSION_MISMATCH")
    r = await client.put(f"{POLICIES_URL}/ontology_policy", headers=admin,
                         json={"version": 0, "value": {}, "reason": "담당 900101-1234567"})
    assert (r.status_code, r.json()["error"]["code"]) == (400, "VALIDATION_FAILED")
    assert await owner.fetchval("SELECT count(*) FROM system_setting WHERE setting_key <> ALL($1::text[])",
                                ["active_packs", "pack_gate_mode", "public_ojt_questions"]) == 0
    assert await _policy_audits(owner) == []

    # 새 행(판 0 → 1), 감사 한 줄(전 = 기본값), APP 스냅샷은 바로, APP 만 읽는 키라 sync_details.pipe 는 null
    onto = {"create_defaults": {"term_type": "form", "security_level": "D"}}
    r = await client.put(f"{POLICIES_URL}/ontology_policy", headers=admin,
                         json={"version": 0, "value": onto, "reason": "용어 기본값 변경 010-1234-5678"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["version"] == 1 and body["sync_details"] == {"app": "synced", "pipe": None}
    assert body["value"]["create_defaults"] == onto["create_defaults"]
    assert app.state.settings_snapshot.ontology_policy.create_defaults.term_type == "form"
    [first] = await _policy_audits(owner)
    assert first["actor"] == ADMIN_ID and first["key"] == "ontology_policy"
    assert (first["before_version"], first["after_version"]) == (0, 1)
    assert first["before"] == DEFAULTS["ontology_policy"].model_dump(mode="json") and first["after"] == body["value"]
    assert "010-1234-5678" not in first["reason"] and first["trace_id"].startswith("adm-")
    r = await client.put(f"{POLICIES_URL}/ontology_policy", headers=admin, json={"version": 0, "value": {}, "reason": "다시"})
    assert r.status_code == 409

    # 같은 판 두 요청이 동시에 오면 하나만
    a, b = await asyncio.gather(*(client.put(f"{POLICIES_URL}/ontology_policy", headers=admin,
                                             json={"version": 1, "value": {}, "reason": f"동시 {n}"}) for n in (1, 2)))
    assert sorted((a.status_code, b.status_code)) == [200, 409]
    audits = await _policy_audits(owner)
    assert len(audits) == 2 and (audits[1]["before_version"], audits[1]["after_version"]) == (1, 2)
    assert audits[1]["before"] == first["after"]

    # 쓰는 곳이 DB 함수와 스트리밍인 키: 저장하고 다시 읽음
    rules = DEFAULTS["anomaly_rules"].model_dump(mode="json") | {"keep_days": 30}
    r = await client.put(f"{POLICIES_URL}/anomaly_rules", headers=admin, json={"version": 0, "value": rules, "reason": "보관을 줄임"})
    assert r.status_code == 200, r.text
    assert (r.json()["value"], r.json()["sync_details"]) == (rules, {"app": "synced", "pipe": None})
    saved, = (i for i in (await client.get(POLICIES_URL, headers=admin)).json()["items"] if i["key"] == "anomaly_rules")
    assert (saved["value"], saved["version"], saved["is_default"]) == (rules, 1, False)

    # PIPE 도 읽는 키: 커밋 뒤 reload → sync_details, 두 앱 스냅샷이 바로 같은 값
    wf = json.loads(_employee_upload_off())
    r = await client.put(f"{POLICIES_URL}/upload_review_permissions", headers=chief,
                         json={"version": 0, "value": wf, "reason": "직원 업로드 중지"})
    assert r.status_code == 200, r.text
    assert r.json()["sync_details"] == {"app": "synced", "pipe": "synced"}
    assert not [r for r in pipe.state.settings_snapshot.upload_review_permissions.rules if "EMPLOYEE" in r.who.roles]
    assert app.state.settings_snapshot.upload_review_permissions == pipe.state.settings_snapshot.upload_review_permissions
    listed = {i["key"]: i for i in (await client.get(POLICIES_URL, headers=chief)).json()["items"]}
    assert (listed["ontology_policy"]["version"], listed["ontology_policy"]["is_default"]) == (2, False)
    assert listed["feature_permissions"]["is_default"] is True
    assert dict(pipe.state.settings_snapshot.policy_versions) == {
        "upload_review_permissions": 1, "input_pii_policy": 0, "request_limits": 0, "upload_formats": 0, "builder_limits": 0, "document_view_permissions": 0, "document_permissions": 0, "roles": 0, "feature_permissions": 0}

    # PIPE 가 새 값을 검증에서 거르고 이전 값을 쓰면(롤링 중 모델이 다른 PIPE 흉내) 거짓 synced 없이 stale
    real_read = pipe_snapshot.read_policies

    def pipe_rejects(rows, keys, current=None):
        return real_read({**rows, "upload_review_permissions": ("{}x", rows["upload_review_permissions"][1])}, keys, current)

    with patch.object(pipe_snapshot, "read_policies", pipe_rejects):
        r = await client.put(f"{POLICIES_URL}/upload_review_permissions", headers=chief,
                             json={"version": 1, "value": wf, "reason": "같은 값 다시"})
    assert r.status_code == 200 and r.json()["version"] == 2, r.text
    assert r.json()["sync_details"] == {"app": "synced", "pipe": "stale"}

    # 증분 전 DB: 감사가 거부되면 503 이고 값 · 판은 그대로, 운영 로그는 액션 이름만
    await _restore_guard_without_increment(owner)
    with caplog.at_level(logging.ERROR):
        r = await client.put(f"{POLICIES_URL}/ontology_policy", headers=admin, json={"version": 2, "value": {}, "reason": "증분 전"})
    assert (r.status_code, r.json()["error"]["code"]) == (503, "SERVICE_UNAVAILABLE")
    assert await owner.fetchval("SELECT version FROM system_setting WHERE setting_key = 'ontology_policy'") == 2
    assert len(await _policy_audits(owner)) == 5
    [missing] = [rec for rec in caplog.records if getattr(rec, "event", None) == "db.privilege_missing"]
    assert missing.action == "policy_update" and not hasattr(missing, "user_id") and str(ADMIN_ID) not in caplog.text


def _review_roles(change) -> dict:
    raw = DEFAULT_WORKFLOW_POLICY.model_dump(mode="json")
    change(raw["review"]["roles"])
    return read_old(raw).model_dump(mode="json")


async def _seed_waiting(owner, doc_id: str, dept_owner: str) -> None:
    """검수 대기 판 하나뿐인 C급 사규."""
    head = f"---\ndoc_id: {doc_id}\ndept_owner: {dept_owner}\nallowed_depts: [ALL_EMP]\nsecurity_level: C\n---\n# 본문\n"
    await owner.execute("INSERT INTO document (doc_id, title, doc_type, source_tier, knowledge_pack, dept_owner, security_level, allowed_depts)"
                        " VALUES ($1, $1, 'official_policy', 1, 'it_service', $2, 'C', '{ALL_EMP}')", doc_id, dept_owner)
    await owner.execute("INSERT INTO document_version (doc_id, doc_version, raw_markdown, content_hash, version_status, effective_from)"
                        " VALUES ($1, 'v1.0', $2, repeat('a', 64), 'pending_review', '2026-01-01')", doc_id, head)


def test_review_rules_the_company_saves_decide_which_documents_open(monkeypatch):
    """기본 검수 역할의 범위를 바꾸거나 빼도 저장되고, 앱을 다시 시작하지 않아도 다음 요청부터 그대로 보인다."""
    async def run():
        async with isolated_db() as db:
            await _seed_base(db.owner)
            for doc_id, dept_owner in (("W-FIN", "FIN"), ("W-HR", "HR")):
                await _seed_waiting(db.owner, doc_id, dept_owner)
            for k, v in _base_app_env(db.dsn("rag_app")).items():
                monkeypatch.setenv(k, v)
            app = api_main.create_app(auth_resolver=_resolver())
            async with app.router.lifespan_context(app), http(app) as client:
                async def seen(actor: str):
                    """(검수 대기 목록, 인사팀 문서 상세의 상태 코드)"""
                    r = await client.get("/admin/v1/documents", headers={"x-actor": actor}, params={"view": "review"})
                    detail = await client.get("/admin/v1/documents/W-HR", headers={"x-actor": actor})
                    return [d["doc_id"] for d in r.json()["documents"]] if r.status_code == 200 else r.status_code, detail.status_code

                both = ["W-FIN", "W-HR"]
                assert [await seen(a) for a in ("admin", "dept_manager_fin", "employee_fin")] == [(both, 200), (["W-FIN"], 404), (403, 403)]
                employee = {"scope": "own_dept", "doc_types": ["official_policy"], "can_approve": True, "can_reject": False}
                for version, (change, actor, want) in enumerate((
                        (lambda roles: roles["DEPT_MANAGER"].update(scope="all"), "dept_manager_fin", (both, 200)),
                        (lambda roles: roles["DEPT_MANAGER"].update(doc_types=["ojt_guide"]), "dept_manager_fin", ([], 404)),
                        (lambda roles: roles.pop("DEPT_MANAGER"), "dept_manager_fin", ([], 404)),
                        (lambda roles: roles["ADMIN"].update(scope="own_dept"), "admin", (["W-FIN"], 200)),
                        (lambda roles: roles.pop("ADMIN"), "admin", ([], 200)),
                        (lambda roles: roles.update(EMPLOYEE=employee), "employee_fin", (["W-FIN"], 404)))):
                    r = await client.put(f"{POLICIES_URL}/upload_review_permissions", headers={"x-actor": "company_admin"},
                                         json={"version": version, "value": _review_roles(change), "reason": "검수 범위 변경"})
                    assert (r.status_code, r.json().get("version")) == (200, version + 1), r.text
                    assert await seen(actor) == want, version
                assert len(await _policy_audits(db.owner)) == 6

    asyncio.run(run())


def test_ojt_updates_stop_with_503_before_the_audit_increment(monkeypatch, caplog):
    async def run():
        async with isolated_db() as db:
            owner = db.owner
            await _seed_base(owner)
            await _restore_guard_without_increment(owner)
            for k, v in _base_app_env(db.dsn("rag_app")).items():
                monkeypatch.setenv(k, v)
            app = api_main.create_app(auth_resolver=_resolver())
            async with app.router.lifespan_context(app), http(app) as client:
                dept_before = await owner.fetchval("SELECT ojt_questions_json::text FROM department WHERE dept_code = 'FIN'")
                pub_before = await owner.fetchrow(
                    "SELECT setting_value::text AS v, version FROM system_setting WHERE setting_key = 'public_ojt_questions'")
                with caplog.at_level(logging.ERROR):
                    for url, actor in (("/admin/v1/departments/FIN/ojt-questions", "dept_manager_fin"),
                                       ("/admin/v1/ojt/public-questions", "admin")):
                        r = await client.put(url, headers={"x-actor": actor}, json={"questions": ["질문1", "질문2", "질문3"]})
                        assert (r.status_code, r.json()["error"]["code"]) == (503, "SERVICE_UNAVAILABLE"), r.text
                assert await owner.fetchval("SELECT ojt_questions_json::text FROM department WHERE dept_code = 'FIN'") == dept_before
                assert await owner.fetchrow(
                    "SELECT setting_value::text AS v, version FROM system_setting WHERE setting_key = 'public_ojt_questions'"
                ) == pub_before
                assert await owner.fetchval("SELECT count(*) FROM auth_audit_log") == 0
                assert [r.action for r in caplog.records if getattr(r, "event", None) == "db.privilege_missing"] == [
                    "ojt_update", "ojt_update"]

    asyncio.run(run())
