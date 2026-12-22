"""정책 저장 · 조회의 오류 경로 실권한 통합 시험: 커밋된 저장은 APP 갱신이 실패해도 200(반영은 `sync_details.app`)."""
import asyncio
from contextlib import ExitStack, asynccontextmanager
from unittest.mock import patch

from test_api_policy_settings import POLICIES_URL, _policy_audits, _resolver
from test_api_rate_limits import http, isolated_db
from test_api_settings import _base_app_env, _seed_base

from rag_api import main as api_main
from rag_api.settings import departments, snapshot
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

    asyncio.run(run())
