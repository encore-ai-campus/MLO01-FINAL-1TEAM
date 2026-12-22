"""정책 저장 · 조회의 오류 경로 실권한 통합 시험: 커밋된 저장은 APP 갱신이 실패해도 200(반영은 `sync_details.app`)."""
import asyncio
import json
import logging
from contextlib import ExitStack, asynccontextmanager
from unittest.mock import patch

from integration_common import drop_setting_checks
from test_api_policy_settings import OBJECT_STORE, POLICIES_URL, _policy_audits, _put_setting, _resolver
from test_api_rate_limits import http, isolated_db
from test_api_settings import _base_app_env, _base_pipe_env, _seed_base

from rag_api import main as api_main
from rag_api.settings import departments, snapshot
from rag_pipeline import main as pipe_main
from rag_shared.cleanse import LABELS
from rag_shared.workflow_policy import DEFAULT_WORKFLOW_POLICY

ADMIN = {"x-actor": "admin"}
WF_KEY = "document_workflow_policy"


class RecordingPipe:
    """PIPE 동기화 호출만 적는 가짜(응답은 늘 synced)."""

    def __init__(self):
        self.calls = []

    async def sync(self, op, version, key=None):
        self.calls.append((op, version, key))
        return "synced"


@asynccontextmanager
async def running_app(monkeypatch, pipe_sync=None):
    async with isolated_db() as db:
        await _seed_base(db.owner)
        for k, v in _base_app_env(db.dsn("rag_app")).items():
            monkeypatch.setenv(k, v)
        app = api_main.create_app(auth_resolver=_resolver(), pipe_sync_client=pipe_sync)
        async with app.router.lifespan_context(app), http(app) as client:
            yield db.owner, app, client


async def listed(client) -> dict:
    r = await client.get(POLICIES_URL, headers=ADMIN)
    assert r.status_code == 200, r.text
    return {i["key"]: i for i in r.json()["items"]}


async def _refresh_down(*_args, **_kwargs):
    raise OSError("refresh down")


def _faults(owner):
    """커밋 직후 APP 갱신 실패 둘: 함수 바꿔치기, 실제 연결 끊기. 둘 다 주기 갱신도 그동안 막아 결과가 갈리지 않게."""
    real_load = snapshot.load_app_snapshot

    async def cut(conn, *, current=None):
        assert await owner.fetchval("SELECT pg_terminate_backend($1, 5000)", conn.get_server_pid())
        return await real_load(conn, current=current)

    return ([patch.object(departments, "load", _refresh_down)],
            [patch.object(snapshot, "load_app_snapshot", cut), patch.object(api_main, "load_app_snapshot", _refresh_down)])


def test_a_committed_save_answers_200_and_app_stale_when_the_refresh_fails(monkeypatch):
    async def run():
        pipe = RecordingPipe()
        async with running_app(monkeypatch, pipe) as (owner, app, client):
            value = DEFAULT_WORKFLOW_POLICY.model_dump(mode="json")
            for version, patches in enumerate(_faults(owner)):
                with ExitStack() as stack:
                    for p in patches:
                        stack.enter_context(p)
                    r = await client.put(f"{POLICIES_URL}/{WF_KEY}", headers=ADMIN,
                                         json={"version": version, "value": value, "reason": "검수 정책 저장"})
                assert r.status_code == 200, r.text
                body = r.json()
                assert body["version"] == version + 1
                assert body["sync_details"] == {"app": "stale", "pipe": "synced"}
                assert pipe.calls[-1] == ("reload", version + 1, WF_KEY)  # APP 갱신이 실패해도 PIPE 는 부름
                assert await owner.fetchval("SELECT version FROM system_setting WHERE setting_key = $1", WF_KEY) == version + 1
                assert len(await _policy_audits(owner)) == version + 1  # 저장 한 번 = 감사 한 줄
                again = await client.put(f"{POLICIES_URL}/{WF_KEY}", headers=ADMIN,
                                         json={"version": version, "value": value, "reason": "같은 판 다시"})
                assert again.status_code == 409
                await asyncio.sleep(0.35)  # 다음 주기(0.1s)에 APP 이 따라옴
                assert app.state.settings_snapshot.policy_versions[WF_KEY] == version + 1
                assert (await listed(client))[WF_KEY]["applied_version"] == version + 1

    asyncio.run(run())


def _with_reviewer_depts(dept_codes: list[str]) -> dict:
    raw = DEFAULT_WORKFLOW_POLICY.model_dump(mode="json")
    raw["review"]["designated_reviewers"] = [{"user_id": "00000000-0000-4000-8000-000000000077", "dept_codes": dept_codes,
                                              "doc_types": ["ojt_guide"], "can_approve": True, "can_reject": False}]
    return raw


def test_designated_reviewer_dept_codes_fit_the_department_column(monkeypatch):
    """부서 코드는 항목마다 1 ~ 32자(department.dept_code VARCHAR(32)) · NUL 금지. 거부하면 판 · 감사 그대로."""
    async def run():
        async with running_app(monkeypatch, RecordingPipe()) as (owner, _app, client):
            async def put(version: int, depts: list[str]):
                return await client.put(f"{POLICIES_URL}/{WF_KEY}", headers=ADMIN,
                                        json={"version": version, "value": _with_reviewer_depts(depts), "reason": "검수자 지정"})
            for version, depts in enumerate((["D" * 32], ["*"])):
                r = await put(version, depts)
                assert (r.status_code, r.json()["version"]) == (200, version + 1), r.text
            for depts in (["D" * 33], ["FI\x00N"]):
                r = await put(2, depts)
                assert (r.status_code, r.json()["error"]["code"]) == (422, "VALIDATION_FAILED"), r.text
                assert r.json()["error"]["field"].startswith("value.review.designated_reviewers")
            assert await owner.fetchval("SELECT version FROM system_setting WHERE setting_key = $1", WF_KEY) == 2
            assert len(await _policy_audits(owner)) == 2

    asyncio.run(run())


BAD_VALUES = ("[1, 2]", "null", '{"audit_logs": {"roles": ["DEPT_MANAGER"]}}')  # 배열 · null · 검증에 떨어지는 객체


def test_one_wrong_key_is_flagged_and_the_list_and_a_fix_still_work(monkeypatch):
    async def run():
        async with running_app(monkeypatch) as (owner, app, client):
            await drop_setting_checks(owner, "admin_features")  # 틀린 값을 DB 에 직접 넣음(증분 20261223_02 전 DB 흉내)
            in_use = app.state.settings_snapshot.admin_features.model_dump(mode="json")
            for n, raw in enumerate(BAD_VALUES, start=1):
                await owner.execute(  # 실행 중 DB 를 직접 고친 흉내(검증 없이)
                    "INSERT INTO system_setting (setting_key, setting_value) VALUES ('admin_features', $1::jsonb)"
                    " ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value,"
                    " version = system_setting.version + 1", raw)
                await asyncio.sleep(0.35)
                items = await listed(client)
                bad = items.pop("admin_features")
                db_version = await owner.fetchval("SELECT version FROM system_setting WHERE setting_key = 'admin_features'")
                assert (bad["is_valid"], bad["version"], bad["value"], bad["is_default"]) == (False, db_version, in_use, False)
                assert bad["applied_version"] == (0 if n == 1 else db_version - 1)  # 이전 값 · 이전 판을 계속 씀
                assert all(i["is_valid"] and i["is_default"] and i["version"] == 0 for i in items.values())
                r = await client.put(f"{POLICIES_URL}/admin_features", headers=ADMIN,
                                     json={"version": db_version, "value": in_use, "reason": "틀린 값 바로잡음"})
                assert r.status_code == 200, r.text
                assert r.json()["sync_details"] == {"app": "synced", "pipe": None}
                audit = (await _policy_audits(owner))[-1]
                assert (audit["before"], audit["before_version"]) == (json.loads(raw), db_version)  # DB 에 있던 원래 JSON
                fixed = (await listed(client))["admin_features"]
                assert (fixed["is_valid"], fixed["version"], fixed["applied_version"]) == (True, db_version + 1, db_version + 1)

    asyncio.run(run())


PACKS_SQL = "UPDATE system_setting SET setting_value = $1::jsonb, version = version + 1 WHERE setting_key = 'active_packs'"


def _pii(mask: tuple[str, ...]) -> str:
    return json.dumps({"block_types": [k for k in LABELS if k not in mask], "mask_types": list(mask)})


def test_a_wrong_or_missing_active_packs_row_still_lets_other_settings_through(monkeypatch, caplog):
    """실행 중 active_packs 가 틀리거나 없으면 팩과 그 판만 이전 값, 나머지 정책은 APP · PIPE 에 새로 반영. 고치면 팩도 따라옴."""
    async def run():
        async with isolated_db() as db:
            owner = db.owner
            await _seed_base(owner)
            await drop_setting_checks(owner, "active_packs")  # 틀린 값을 DB 에 직접 넣음(증분 20261223_02 전 DB 흉내)
            for k, v in _base_app_env(db.dsn("rag_app")).items():
                monkeypatch.setenv(k, v)
            app = api_main.create_app(auth_resolver=_resolver())
            async with app.router.lifespan_context(app):
                for k, v in _base_pipe_env(db.dsn("rag_pipeline")).items():
                    monkeypatch.setenv(k, v)
                pipe = pipe_main.create_app()
                with patch.object(pipe_main.boto3, "client", return_value=OBJECT_STORE):
                    async with pipe.router.lifespan_context(pipe):
                        await _check_packs_isolated(owner, app, pipe, caplog)

    asyncio.run(run())


async def _check_packs_isolated(owner, app, pipe, caplog):
    pack, pack_version = app.state.settings_snapshot.active_pack, app.state.settings_snapshot.active_packs_version
    breakages = (lambda: owner.execute(PACKS_SQL, '{"active_pack": "base"}'),
                 lambda: owner.execute("DELETE FROM system_setting WHERE setting_key = 'active_packs'"))
    for n, (term, breakage) in enumerate(zip(("form", "process"), breakages), start=1):
        with caplog.at_level(logging.WARNING):
            await breakage()
            await _put_setting(owner, "ontology_policy", json.dumps({"create_defaults": {"term_type": term}}))
            await _put_setting(owner, "input_pii_policy", _pii(() if n == 1 else ("phone_number",)))
            await asyncio.sleep(0.35)
        for snap in (app.state.settings_snapshot, pipe.state.settings_snapshot):
            assert (snap.active_pack, snap.active_packs_version) == (pack, pack_version)  # 팩과 그 판만 이전 값
            assert snap.input_pii_policy.mask_types == (() if n == 1 else ("phone_number",))  # 나머지는 새로 반영
            assert snap.policy_versions["input_pii_policy"] == n
        assert app.state.settings_snapshot.ontology_policy.create_defaults.term_type == term
        failed = [r for r in caplog.records if getattr(r, "event", None) == "settings.refresh_failed"
                  and getattr(r, "key", None) == "active_packs"]
        assert failed and not any(hasattr(r, "user_id") for r in failed)
    await owner.execute("INSERT INTO system_setting (setting_key, setting_value) VALUES ('active_packs',"
                        " '{\"active_pack\": \"ecommerce\", \"active_packs\": [\"base\", \"ecommerce\"]}'::jsonb)")
    await asyncio.sleep(0.35)
    assert app.state.settings_snapshot.active_pack == pipe.state.settings_snapshot.active_pack == "ecommerce"
