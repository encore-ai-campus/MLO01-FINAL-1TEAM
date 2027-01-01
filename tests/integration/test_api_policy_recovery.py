"""정책 저장 · 조회의 오류 경로 실권한 통합 시험: 커밋된 저장은 APP 갱신이 실패해도 200(반영은 `sync_details.app`)."""
import asyncio
import json
import os
from contextlib import ExitStack, asynccontextmanager
from unittest.mock import patch

import asyncpg
import pytest
from integration_common import drop_setting_checks
from test_api_policy_settings import POLICIES_URL, _policy_audits, _resolver
from test_api_rate_limits import http, isolated_db
from test_api_settings import _base_app_env, _seed_base
from test_ontology_periodic_reload import until

from rag_api import main as api_main
from rag_api.settings import departments, snapshot
from rag_shared.policy_settings import DEFAULTS
from rag_shared.policy_settings.upload_review_permissions import DEFAULT_UPLOAD_REVIEW_PERMISSIONS

ADMIN = {"x-actor": "admin"}
CHIEF = {"x-actor": "company_admin"}
WF_KEY = "upload_review_permissions"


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
    r = await client.get(POLICIES_URL, headers=CHIEF)
    assert r.status_code == 200, r.text
    return {i["key"]: i for i in r.json()["items"]}


async def _refresh_down(*_args, **_kwargs):
    raise OSError("refresh down")


def _faults():
    """커밋 직후 APP 갱신 실패 둘: 함수 바꿔치기, 실제 연결 끊기. 둘 다 주기 갱신도 그동안 막아 결과가 갈리지 않게."""
    real_load = snapshot.load_app_snapshot

    async def cut(conn, *, current=None):
        # 저장과 주기 갱신이 함께 부르므로 부를 때마다 제 연결을 씀(시험의 owner 를 같이 쓰면 겹칠 때 실패)
        killer = await asyncpg.connect(os.environ["RAG_TEST_DATABASE_URL"])
        try:
            assert await killer.fetchval("SELECT pg_terminate_backend($1, 5000)", conn.get_server_pid())
        finally:
            await killer.close()
        return await real_load(conn, current=current)

    return ([patch.object(departments, "load", _refresh_down)],
            [patch.object(snapshot, "load_app_snapshot", cut)])


def test_a_committed_save_answers_200_and_app_stale_when_the_refresh_fails(monkeypatch):
    async def run():
        pipe = RecordingPipe()
        async with running_app(monkeypatch, pipe) as (owner, app, client):
            value = DEFAULT_UPLOAD_REVIEW_PERMISSIONS.model_dump(mode="json")
            for version, patches in enumerate(_faults()):
                with ExitStack() as stack:
                    for p in patches:
                        stack.enter_context(p)
                    r = await client.put(f"{POLICIES_URL}/{WF_KEY}", headers=CHIEF,
                                         json={"version": version, "value": value, "reason": "검수 정책 저장"})
                assert r.status_code == 200, r.text
                body = r.json()
                assert body["version"] == version + 1
                assert body["sync_details"] == {"app": "stale", "pipe": "synced"}
                assert pipe.calls[-1] == ("reload", version + 1, WF_KEY)  # APP 갱신이 실패해도 PIPE 는 부름
                assert await owner.fetchval("SELECT version FROM system_setting WHERE setting_key = $1", WF_KEY) == version + 1
                assert len(await _policy_audits(owner)) == version + 1  # 저장 한 번 = 감사 한 줄
                again = await client.put(f"{POLICIES_URL}/{WF_KEY}", headers=CHIEF,
                                         json={"version": version, "value": value, "reason": "같은 판 다시"})
                assert again.status_code == 409
                # 다음 주기(0.1s)에 APP 이 따라옴
                assert await until(lambda: app.state.settings_snapshot.policy_versions.get(WF_KEY) == version + 1)
                assert (await listed(client))[WF_KEY]["applied_version"] == version + 1

    asyncio.run(run())


def _with_reviewer_depts(dept_codes: list[str]) -> dict:
    raw = DEFAULT_UPLOAD_REVIEW_PERMISSIONS.model_dump(mode="json")
    raw["rules"].append({"who": {"roles": ["EMPLOYEE"], "depts": dept_codes}, "scope": "all", "doc_types": ["ojt_guide"], "actions": ["approve"]})
    return raw


def test_designated_reviewer_dept_codes_fit_the_department_column(monkeypatch):
    """부서 코드는 항목마다 1 ~ 32자(department.dept_code VARCHAR(32)) · NUL 금지. 거부하면 판 · 감사 그대로."""
    async def run():
        async with running_app(monkeypatch, RecordingPipe()) as (owner, _app, client):
            await owner.execute("INSERT INTO department (dept_code, default_name, layer_group) VALUES (repeat('D', 32), '긴 코드', 'business')")

            async def put(version: int, depts: list[str]):
                return await client.put(f"{POLICIES_URL}/{WF_KEY}", headers=CHIEF,
                                        json={"version": version, "value": _with_reviewer_depts(depts), "reason": "검수자 지정"})
            for version, depts in enumerate((["D" * 32], ["*"])):
                r = await put(version, depts)
                assert (r.status_code, r.json()["version"]) == (200, version + 1), r.text
            for depts in (["D" * 33], ["FI\x00N"]):
                r = await put(2, depts)
                assert (r.status_code, r.json()["error"]["code"]) == (422, "VALIDATION_FAILED"), r.text
                assert r.json()["error"]["field"].startswith("value.rules")
            assert await owner.fetchval("SELECT version FROM system_setting WHERE setting_key = $1", WF_KEY) == 2
            assert len(await _policy_audits(owner)) == 2

    asyncio.run(run())


def _changed(key: str, part: str, field: str, codes: list[str]) -> dict:
    """`key` 의 기본값에서 `part` 의 마지막 줄에 부서 코드를 적은 값."""
    raw = DEFAULTS[key].model_dump(mode="json")
    row = raw[part][-1]
    (row["who"] if field == "who.depts" else row)[field.removeprefix("who.")] = codes
    return raw


@pytest.mark.parametrize("key, part, field", [
    ("document_permissions", "rules", "who.depts"), ("document_permissions", "rules", "scope"),
    ("upload_review_permissions", "rules", "who.depts"), ("upload_review_permissions", "rules", "scope"),
    ("upload_review_permissions", "deny", "who.depts")])
def test_a_department_that_does_not_exist_is_refused_when_saved(monkeypatch, key, part, field):
    """422 와 그 칸을 알림, 판 · 감사 그대로. 폐지된 부서는 받음. 이미 저장된 없는 코드는 그대로 돌고 다음에 저장할 때 걸림."""
    async def run():
        async with running_app(monkeypatch, RecordingPipe()) as (owner, app, client):
            await owner.execute("UPDATE department SET is_active = false WHERE dept_code = 'HR'")

            async def put(version: int, codes: list[str]):
                return await client.put(f"{POLICIES_URL}/{key}", headers=CHIEF,
                                        json={"version": version, "value": _changed(key, part, field, codes), "reason": "부서 지정"})
            for codes in (["own_depts"], ["FIN", "fin"]):
                r = await put(0, codes)
                assert (r.status_code, r.json()["error"]["code"]) == (422, "VALIDATION_FAILED"), r.text
                assert r.json()["error"]["field"] == f"value.{part}.{len(DEFAULTS[key].model_dump()[part]) - 1}.{field}"
                assert f"'{codes[-1]}'" in r.json()["error"]["message"]
            assert await owner.fetchval("SELECT count(*) FROM system_setting WHERE setting_key = $1", key) == 0
            assert await _policy_audits(owner) == []

            r = await put(0, ["FIN", "HR"])
            assert (r.status_code, r.json()["version"]) == (200, 1), r.text

            stored = _changed(key, part, field, ["own_depts"])  # 이 검사가 생기기 전에 저장된 값
            await owner.execute("UPDATE system_setting SET setting_value = $2::jsonb, version = 2 WHERE setting_key = $1", key, json.dumps(stored))
            await asyncio.sleep(0.35)
            assert getattr(app.state.settings_snapshot, key).model_dump(mode="json") == stored
            assert (await listed(client))[key]["is_valid"] is True
            assert (await put(2, ["own_depts"])).status_code == 422
            assert (await put(2, ["FIN"])).status_code == 200

    asyncio.run(run())


def _late_first_read():
    """첫 스냅샷 읽기(주기 갱신)만 읽은 뒤 `gate` 까지 붙잡아 늦게 끝나게 함(느린 DB · 네트워크 흉내). (바꿀 함수, 읽음, gate)."""
    real = snapshot.load_app_snapshot
    loaded, gate, armed = asyncio.Event(), asyncio.Event(), [True]

    async def late(conn, *, current=None):
        snap = await real(conn, current=current)
        if armed[0]:
            armed[0] = False
            loaded.set()
            await gate.wait()
        return snap
    return late, loaded, gate


def test_a_late_periodic_refresh_cannot_undo_a_save(monkeypatch):
    """저장 전에 시작한 주기 갱신이 늦게 끝나도 저장한 판이 남고, 응답의 synced 가 맞음."""
    async def run():
        async with running_app(monkeypatch, RecordingPipe()) as (_owner, app, client):
            late, loaded, gate = _late_first_read()
            with patch.object(snapshot, "load_app_snapshot", late):
                await asyncio.wait_for(loaded.wait(), 3)
                put = asyncio.create_task(client.put(f"{POLICIES_URL}/{WF_KEY}", headers=CHIEF, json={
                    "version": 0, "value": DEFAULT_UPLOAD_REVIEW_PERMISSIONS.model_dump(mode="json"), "reason": "경합 확인"}))
                await asyncio.sleep(0.2)
                gate.set()
                r = await put
                assert r.status_code == 200, r.text
                assert r.json()["sync_details"] == {"app": "synced", "pipe": "synced"}
                await asyncio.sleep(0.03)  # 늦은 갱신이 끝날 틈(다음 주기 0.1초 전)
                assert app.state.settings_snapshot.policy_versions[WF_KEY] == 1

    asyncio.run(run())


def test_a_rewound_version_with_a_failed_refresh_is_stale(monkeypatch):
    """행을 지웠다 다시 만들어 판이 되감긴 뒤 이 APP 의 갱신이 실패하면, 옛 큰 판이 남아 있어도 stale."""
    async def run():
        async with running_app(monkeypatch, RecordingPipe()) as (owner, app, client):
            async def put(version: int):
                return await client.put(f"{POLICIES_URL}/{WF_KEY}", headers=CHIEF, json={
                    "version": version, "value": DEFAULT_UPLOAD_REVIEW_PERMISSIONS.model_dump(mode="json"), "reason": "판 되감기"})
            for version in (0, 1):
                assert (await put(version)).json()["sync_details"]["app"] == "synced"
            assert app.state.settings_snapshot.policy_versions[WF_KEY] == 2
            with patch.object(departments, "load", _refresh_down):  # 주기 갱신 포함 이 APP 의 갱신이 모두 실패
                await owner.execute("DELETE FROM system_setting WHERE setting_key = $1", WF_KEY)
                r = await put(0)
                assert (r.status_code, r.json()["version"]) == (200, 1), r.text
                assert r.json()["sync_details"]["app"] == "stale"
                assert app.state.settings_snapshot.policy_versions[WF_KEY] == 2
            await asyncio.sleep(0.35)
            assert app.state.settings_snapshot.policy_versions[WF_KEY] == 1

    asyncio.run(run())


def test_saves_beyond_the_pool_size_do_not_block_each_other(monkeypatch):
    """풀(3)보다 많은 저장 · 팩 조회가 늦게 끝나는 주기 갱신과 겹쳐도 모두 끝나고, 마지막에 저장한 판이 남음."""
    monkeypatch.setenv("DB_POOL_SIZE", "3")

    async def run():
        async with running_app(monkeypatch, RecordingPipe()) as (owner, app, client):
            late, loaded, gate = _late_first_read()
            with patch.object(snapshot, "load_app_snapshot", late):
                await asyncio.wait_for(loaded.wait(), 3)
                saves = [client.put("/admin/v1/ojt/public-questions", headers=ADMIN,
                                    json={"questions": [f"질문 {n}-{i}" for i in range(3)]}) for n in range(9)]
                reads = [client.get("/admin/v1/packs", headers=ADMIN) for _ in range(3)]
                calls = asyncio.gather(*saves, *reads)
                await asyncio.sleep(0.2)
                gate.set()
                done = await asyncio.wait_for(calls, 10)
            assert [r.status_code for r in done] == [200] * 12, [r.text for r in done if r.status_code != 200]
            db_version = await owner.fetchval("SELECT version FROM system_setting WHERE setting_key = 'public_ojt_questions'")
            assert app.state.settings_snapshot.public_ojt_version == db_version

    asyncio.run(run())


BAD_VALUES = ("[1, 2]", "null", '{"rules": [{"who": {"roles": ["DEPT_MANAGER"]}, "scope": "own_dept", "actions": ["view_audit"]}]}')  # 배열 · null · 검증에 떨어지는 객체


def test_one_wrong_key_is_flagged_and_the_list_and_a_fix_still_work(monkeypatch):
    async def run():
        async with running_app(monkeypatch) as (owner, app, client):
            await drop_setting_checks(owner, "feature_permissions")  # 틀린 값을 DB 에 직접 넣음(증분 20261223_02 전 DB 흉내)
            in_use = app.state.settings_snapshot.feature_permissions.model_dump(mode="json")
            for n, raw in enumerate(BAD_VALUES, start=1):
                await owner.execute(  # 실행 중 DB 를 직접 고친 흉내(검증 없이)
                    "INSERT INTO system_setting (setting_key, setting_value) VALUES ('feature_permissions', $1::jsonb)"
                    " ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value,"
                    " version = system_setting.version + 1", raw)
                await asyncio.sleep(0.35)
                items = await listed(client)
                bad = items.pop("feature_permissions")
                db_version = await owner.fetchval("SELECT version FROM system_setting WHERE setting_key = 'feature_permissions'")
                assert (bad["is_valid"], bad["version"], bad["value"], bad["is_default"]) == (False, db_version, in_use, False)
                assert bad["applied_version"] == (0 if n == 1 else db_version - 1)  # 이전 값 · 이전 판을 계속 씀
                assert items.pop("pack_gate_mode")["version"] == 1  # 증분이 심은 줄
                assert all(i["is_valid"] and i["is_default"] and i["version"] == 0 for i in items.values())
                r = await client.put(f"{POLICIES_URL}/feature_permissions", headers=CHIEF,
                                     json={"version": db_version, "value": in_use, "reason": "틀린 값 바로잡음"})
                assert r.status_code == 200, r.text
                assert r.json()["sync_details"] == {"app": "synced", "pipe": "unreachable"}  # 접수 앱도 읽는 키인데 이 시험에는 접수 앱이 없음
                audit = (await _policy_audits(owner))[-1]
                assert (audit["before"], audit["before_version"]) == (json.loads(raw), db_version)  # DB 에 있던 원래 JSON
                fixed = (await listed(client))["feature_permissions"]
                assert (fixed["is_valid"], fixed["version"], fixed["applied_version"]) == (True, db_version + 1, db_version + 1)

    asyncio.run(run())
