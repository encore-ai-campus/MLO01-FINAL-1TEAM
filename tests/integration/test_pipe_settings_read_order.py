"""PIPE 설정 스냅샷도 읽기 차례 번호로(APP 과 같은 규칙, `reload_pipe_snapshot`): 먼저 시작해 늦게 끝난 읽기(주기 갱신 · 내부 reload)는
뒤에 시작한 읽기가 적용한 새 판을 덮지 않음. 실제 PIPE 앱(주기 갱신 · 내부 동기화 경로) + 격리 DB(`rag_pipeline` 권한)."""
import asyncio
import json
import sys
from contextlib import ExitStack, asynccontextmanager
from unittest.mock import patch

import httpx
from test_api_policy_settings import _employee_upload_off, _memory_store, _put_setting, _resolver
from test_api_rate_limits import isolated_db, role_pool
from test_api_settings import SYNC_TOKEN, _base_pipe_env, _seed_base

from rag_pipeline import internal_sync, main as pipe_main, settings_snapshot as pipe_snapshot
from rag_shared.cleanse import LABELS
from rag_shared.internal_http import SETTINGS_SYNC_PATH, SETTINGS_SYNC_TOKEN_HEADER
from rag_shared.policy_settings import DEFAULTS
from rag_shared.rate_limits import create_limiter
from rag_shared.policy_settings.upload_review_permissions import DEFAULT_UPLOAD_REVIEW_PERMISSIONS

WF, PII = "upload_review_permissions", "input_pii_policy"
V1, V2 = (1, 1), (2, 2)  # (WF 판, PII 판)
UPLOAD = "/admin/v1/ingestion/uploads"
REFRESH_S = 3  # 멈춘 주기 읽기는 그 시도의 시간 제한(한 주기) 안에 풀고, 확인은 다음 주기 전에 끝남(주기 읽기 횟수로 확인)
MD = ('---\ndoc_id: IT-FIN-951\ntitle: "순서 시험"\ndoc_type: ojt_guide\nsource_tier: 1\nknowledge_pack: it_service\n'
      'dept_owner: FIN\nallowed_depts: [ALL_EMP]\nsecurity_level: C\neffective_from: "2026-12-10"\n---\n# 순서 시험\n\n본문\n')


def _pii_v2() -> str:  # 2판: 연락처도 거부
    block = [*DEFAULTS[PII].block_types, "phone_number"]
    return json.dumps({"block_types": block, "mask_types": [k for k in LABELS if k not in block]})


def _called_from(name: str) -> bool:
    f = sys._getframe(1)
    while f is not None and f.f_code.co_name != name:
        f = f.f_back
    return f is not None


class HoldFirstRead:
    """caller 가 부른 첫 스냅샷 읽기를 읽은 직후 멈춤(읽은 값은 그대로 돌려줌). caller 가 부른 읽기 횟수를 셈."""

    def __init__(self, caller: str):
        self.caller, self.calls, self.real = caller, 0, pipe_snapshot.load_pipe_snapshot
        self.read, self.release = asyncio.Event(), asyncio.Event()

    async def __call__(self, conn, *, current=None):
        mine = _called_from(self.caller)
        snap = await self.real(conn, current=current)
        if mine:
            self.calls += 1
            if self.calls == 1:
                self.read.set()
                await self.release.wait()
        return snap

    def patched(self) -> ExitStack:
        stack = ExitStack()  # 모듈마다 import 한 이름이 있으면 모두(시작 때 읽기는 이미 끝남)
        for mod in (pipe_main, internal_sync, pipe_snapshot):
            if hasattr(mod, "load_pipe_snapshot"):
                stack.enter_context(patch.object(mod, "load_pipe_snapshot", self))
        return stack


@asynccontextmanager
async def _pipe(monkeypatch, refresh_s: float):
    async with isolated_db() as db:
        owner = db.owner
        await _seed_base(owner)
        async with role_pool(db, "rag_app") as api:  # 호출 한도 정책은 APP 이 게시(PIPE 는 읽기만)
            await create_limiter(api, publisher=True)
        await _put_setting(owner, WF, DEFAULT_UPLOAD_REVIEW_PERMISSIONS.model_dump_json())  # 1판
        await _put_setting(owner, PII, DEFAULTS[PII].model_dump_json())
        for k, v in _base_pipe_env(db.dsn("rag_pipeline"), {"SETTINGS_REFRESH_S": str(refresh_s)}).items():
            monkeypatch.setenv(k, v)
        pipe = pipe_main.create_app(auth_resolver=_resolver())
        with patch.object(pipe_main, "build_original_store", side_effect=_memory_store):
            async with pipe.router.lifespan_context(pipe), httpx.AsyncClient(
                base_url="https://pipe.internal", transport=httpx.ASGITransport(app=pipe),
            ) as client:
                assert _versions(await _sync(client, "probe")) == V1
                yield owner, pipe, client


async def _save_v2(owner) -> None:
    await _put_setting(owner, WF, _employee_upload_off())
    await _put_setting(owner, PII, _pii_v2())


async def _sync(client, op: str) -> dict:
    r = await client.post(SETTINGS_SYNC_PATH, json={"op": op}, headers={SETTINGS_SYNC_TOKEN_HEADER: SYNC_TOKEN})
    assert r.status_code == 200, r.text
    return r.json()


def _versions(body: dict) -> tuple[int, int]:
    return body["policy_versions"][WF], body["policy_versions"][PII]


def _upload(client, actor: str, reason: str = ""):
    return client.post(UPLOAD, data={"mode": "new", "reason": reason},
                       files={"file": ("doc.md", MD.encode(), "text/markdown")}, headers={"x-actor": actor})


def test_a_late_periodic_read_does_not_undo_a_reload(monkeypatch):
    """주기 읽기가 1판을 읽고 멈춘 사이 reload 가 2판을 적용 → 주기 읽기를 풀어도 다음 주기 전까지 2판(업로드 권한 · 입력 개인정보)."""
    async def run():
        async with _pipe(monkeypatch, REFRESH_S) as (owner, pipe, client):
            hold = HoldFirstRead("_refresh_settings")
            with hold.patched():
                await asyncio.wait_for(hold.read.wait(), REFRESH_S + 3)
                await _save_v2(owner)
                assert _versions(await _sync(client, "reload")) == V2
                hold.release.set()
                await asyncio.sleep(0.5)  # 풀린 주기 읽기가 끝까지(연결 돌려주기 · 적용 여부) 가게. 다음 주기(3초)보다 짧음
                assert _versions(await _sync(client, "probe")) == V2
                denied = await _upload(client, "employee_fin")
                assert (denied.status_code, denied.json()["error"]["code"]) == (403, "ROLE_REQUIRED"), denied.text
                assert denied.json()["error"]["message"] == "이 일을 할 권한이 없습니다."
                blocked = await _upload(client, "admin", "연락처 010-1234-5678")
                assert blocked.status_code == 400, blocked.text
                assert blocked.json()["error"]["issues"] == ["DATA:PII_IN_REASON:phone_number"]
                assert "phone_number" in pipe.state.settings_snapshot.input_pii_policy.block_types
                assert hold.calls == 1  # 다음 주기 읽기는 아직

    asyncio.run(asyncio.wait_for(run(), 30))


def test_reloads_that_end_in_reverse_order_keep_the_newer_snapshot(monkeypatch):
    """먼저 시작한 reload 가 1판을 읽고 멈춘 사이 뒤에 시작한 reload 가 2판을 적용 → 먼저 것을 풀어도 상태 · 그 응답 모두 2판."""
    async def run():
        async with _pipe(monkeypatch, 600) as (owner, pipe, client):  # 주기 갱신이 끼지 않게
            hold = HoldFirstRead("sync_settings")
            with hold.patched():
                first = asyncio.create_task(_sync(client, "reload"))
                await asyncio.wait_for(hold.read.wait(), 3)
                await _save_v2(owner)
                assert _versions(await _sync(client, "reload")) == V2
                hold.release.set()
                assert _versions(await asyncio.wait_for(first, 3)) == V2
                assert _versions({"policy_versions": pipe.state.settings_snapshot.policy_versions}) == V2
                assert _versions(await _sync(client, "probe")) == V2

    asyncio.run(asyncio.wait_for(run(), 30))
