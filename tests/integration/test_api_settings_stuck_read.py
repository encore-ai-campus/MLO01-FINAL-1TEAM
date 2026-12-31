"""설정 스냅샷 읽기 하나가 멈추거나 늦게 끝나도 그 읽기만 기다림: 다른 저장 · 업무 팩 조회 · 연결 풀은 막히지 않고, 늦은 옛 읽기는
새 스냅샷을 덮지 않으며 다음 주기에 맞춰짐(`reload_app_snapshot` 읽기 차례 번호)."""
import asyncio
import json
import sys
import time
from unittest.mock import patch
from urllib.parse import urlsplit

import pytest
from test_api_policy_recovery import ADMIN, CHIEF, WF_KEY, RecordingPipe, running_app
from test_api_policy_settings import POLICIES_URL, _put_setting, _resolver
from test_api_rate_limits import http, isolated_db
from test_api_settings import _base_app_env, _seed_base

from rag_api import main as api_main
from rag_api.settings import departments, snapshot
from rag_shared.policy_settings.upload_review_permissions import DEFAULT_UPLOAD_REVIEW_PERMISSIONS

LIMIT_S = 3  # 갱신 한 번의 상한 = max(SETTINGS_REFRESH_S 0.1, DB_CONNECT_TIMEOUT_S)


class HoldingProxy:
    """PG 앞 TCP 중계. `hold` 에 든 클라이언트 포트의 연결만 서버→클라이언트 바이트를 붙잡음(그 연결만 답이 없음, 취소 요청은 지나감)."""

    def __init__(self, upstream_port: int):
        self.upstream_port, self.hold = upstream_port, set()

    async def start(self) -> int:
        self.server = await asyncio.start_server(self._client, "127.0.0.1", 0)
        return self.server.sockets[0].getsockname()[1]

    async def _client(self, r, w):
        try:
            ur, uw = await asyncio.open_connection("127.0.0.1", self.upstream_port)
        except OSError:
            w.close()
            return
        await asyncio.gather(self._pipe(r, uw, None), self._pipe(ur, w, w.get_extra_info("peername")[1]),
                             return_exceptions=True)

    async def _pipe(self, r, w, port):
        try:
            while data := await r.read(65536):
                while port in self.hold:
                    await asyncio.sleep(0.01)
                w.write(data)
                await w.drain()
        finally:
            w.close()


def _called_from(name: str) -> bool:
    f = sys._getframe(1)
    while f is not None and f.f_code.co_name != name:
        f = f.f_back
    return f is not None


def _freeze_first_read_from(proxy: HoldingProxy, caller: str, frozen: asyncio.Event):
    """스냅샷 읽기 트랜잭션 안(`departments.load`)에서 caller 가 부른 첫 읽기의 연결을 멈춤."""
    real = departments.load

    async def load(conn, pack):
        if not frozen.is_set() and _called_from(caller):
            proxy.hold.add(getattr(conn, "_con", conn)._transport.get_extra_info("sockname")[1])
            frozen.set()
        return await real(conn, pack)
    return load


def _put(client, version: int, reason: str):
    return client.put(f"{POLICIES_URL}/{WF_KEY}", headers=CHIEF, json={
        "version": version, "value": DEFAULT_UPLOAD_REVIEW_PERMISSIONS.model_dump(mode="json"), "reason": reason})


def _term(app) -> str:
    return app.state.settings_snapshot.ontology_policy.create_defaults.term_type


async def _while_frozen(owner, app, client) -> None:
    """상한(3초)이 지난 뒤에도 다른 저장은 바로 synced, 업무 팩 조회 · 목록은 바로 답하고 풀은 마르지 않음."""
    pool = app.state.pool
    await asyncio.sleep(LIMIT_S + 0.2)
    v = await owner.fetchval("SELECT coalesce(max(version), 0) FROM system_setting WHERE setting_key = $1", WF_KEY)
    t = time.perf_counter()
    r = await asyncio.wait_for(_put(client, v, "다른 저장"), LIMIT_S + 2)
    assert (r.status_code, r.json()["sync_details"]["app"]) == (200, "synced"), r.text
    # 상한을 기다리지 않음. 부하 없이 약 0.2초, CPU 를 모두 쓰는 부하에서 1.04초까지 봄 → 기준과 상한 사이를 1초 둠
    assert (took := time.perf_counter() - t) < LIMIT_S - 1, took
    assert app.state.settings_snapshot.policy_versions[WF_KEY] == v + 1
    reads = [client.get("/admin/v1/packs", headers=ADMIN) for _ in range(6)] + [client.get(POLICIES_URL, headers=ADMIN)]
    done = await asyncio.wait_for(asyncio.gather(*reads), LIMIT_S - 1)
    assert [d.status_code for d in done] == [200] * 7, [d.text for d in done if d.status_code != 200]
    assert pool.get_idle_size() > 0  # 마르지 않음(멈춘 연결 하나 + 그 순간의 주기 작업만 씀)


async def _freeze_and_check(owner, app, client, proxy: HoldingProxy, caller: str) -> None:
    frozen, first = asyncio.Event(), None
    try:
        with patch.object(departments, "load", _freeze_first_read_from(proxy, caller, frozen)):
            if caller == "_refresh_settings":  # 주기 갱신이 읽기 트랜잭션에 들어가게 DB 를 직접 바꿈
                await _put_setting(owner, "ontology_policy", json.dumps({"create_defaults": {"term_type": "form"}}))
            else:
                first = asyncio.create_task(_put(client, 0, "멈출 저장"))
            await asyncio.wait_for(frozen.wait(), 3)
            await _while_frozen(owner, app, client)
    finally:  # 앱을 닫기 전에 풂: 멈춘 연결을 둔 채 닫으면 풀 닫기가 그 연결을 기다림
        proxy.hold.clear()
    if first is not None:  # 멈춘 저장 자신은 연결이 풀린 뒤 커밋된 대로 200
        assert (await asyncio.wait_for(first, 5)).status_code == 200


@pytest.mark.parametrize("caller", ["_refresh_settings", "refresh_app_snapshot"])
def test_one_frozen_connection_in_a_settings_read_holds_up_only_that_read(monkeypatch, caller):
    """주기 갱신 또는 저장 직후 갱신의 읽기 트랜잭션 안에서 연결 하나가 답을 멈춰도 그 일만 기다림."""
    async def run():
        async with isolated_db() as db:
            await _seed_base(db.owner)
            up = urlsplit(db.dsn("rag_app"))
            proxy = HoldingProxy(up.port)
            dsn = up._replace(netloc=f"{up.username}@127.0.0.1:{await proxy.start()}").geturl()
            for k, v in _base_app_env(dsn, {"DB_CONNECT_TIMEOUT_S": str(LIMIT_S), "DB_POOL_SIZE": "4"}).items():
                monkeypatch.setenv(k, v)
            app = api_main.create_app(auth_resolver=_resolver(), pipe_sync_client=RecordingPipe())
            try:
                async with app.router.lifespan_context(app), http(app) as client:
                    await _freeze_and_check(db.owner, app, client, proxy, caller)
            finally:
                proxy.server.close()

    asyncio.run(asyncio.wait_for(run(), 25))


def test_a_late_read_is_dropped_and_the_next_cycle_catches_up(monkeypatch):
    """먼저 시작했지만 늦게 끝난 주기 갱신의 읽기는 뒤에 시작한 읽기가 적용한 스냅샷을 덮지 않고, 다음 주기에 DB 를 따라옴."""
    real = snapshot.load_app_snapshot
    started, gate, finished, armed = asyncio.Event(), asyncio.Event(), asyncio.Event(), [True]

    async def late(conn, *, current=None):  # 첫 읽기(주기 갱신)는 번호를 받은 뒤 gate 까지 기다렸다가 읽음
        if not armed[0]:
            return await real(conn, current=current)
        armed[0] = False
        started.set()
        await gate.wait()
        snap = await real(conn, current=current)
        finished.set()
        return snap

    async def run():
        async with running_app(monkeypatch, RecordingPipe()) as (owner, app, client):
            with patch.object(snapshot, "load_app_snapshot", late):
                await asyncio.wait_for(started.wait(), 3)
                r = await asyncio.wait_for(client.get("/admin/v1/packs", headers=ADMIN), 2)  # 뒤에 시작한 읽기가 먼저 적용
                assert r.status_code == 200, r.text
                before = _term(app)
                await _put_setting(owner, "ontology_policy", json.dumps({"create_defaults": {"term_type": "form"}}))
                gate.set()
                await asyncio.wait_for(finished.wait(), 3)
                await asyncio.sleep(0)
                assert _term(app) == before != "form"  # 늦게 끝난 읽기는 새 값을 읽었어도 버려짐
                for _ in range(100):
                    if _term(app) == "form":
                        break
                    await asyncio.sleep(0.01)
                assert _term(app) == "form"

    asyncio.run(asyncio.wait_for(run(), 20))
