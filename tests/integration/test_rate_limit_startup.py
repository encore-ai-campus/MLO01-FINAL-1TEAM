"""호출 한도가 켜진 채 셀 수 없는 서버에서 두 앱을 실제로 띄움(uvicorn): 할 일을 말하고 멈추는지, 끄면 뜨는지(`api_limits.md`)."""
import asyncio
import os
import socket
import sys
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest
import yaml
from fakes import tiny_tokenizer_path, tiny_tokenizer_sha256
from storage_fakes import prepare_folder
from test_api_rate_limits import isolated_db, role_pool

from rag_shared import rate_limits as rate
from rag_shared.rate_settings import DEFAULT_PATH

ONE, TWO = "11" * 32, "22" * 32
APP, PIPE = ("rag_api.main:app", "rag_app", "/health"), ("rag_pipeline.main:app", "rag_pipeline", "/healthz")
DOCUMENT = "/api/v1/documents/NONE-1"


@dataclass
class Server:
    db: object
    folder: Path

    def off(self, version: int = 99) -> str:
        """회사가 끄는 방법: 기본 파일을 복사해 두 줄만 고침."""
        text = DEFAULT_PATH.read_text(encoding="utf-8")
        shipped = yaml.safe_load(text)["version"]
        path = self.folder / f"off-{version}.yaml"
        path.write_text(text.replace(f"version: {shipped}\n", f"version: {version}\n").replace("  enabled: true\n", "  enabled: false\n"), encoding="utf-8")
        return str(path)

    @asynccontextmanager
    async def run(self, app, *, key: str | None = None, limits: str | None = None):
        """(뜬 앱의 클라이언트 또는 None, 그때까지 앱이 낸 글). 파일을 주지 않으면 기본 파일."""
        target, role, health = app
        with socket.socket() as taken:
            taken.bind(("127.0.0.1", 0))
            port = taken.getsockname()[1]
        env = {k: v for k, v in os.environ.items() if k not in ("RAG_API_LIMITS_FILE", "RAG_RATE_LIMIT_KEY")} | {
            "PYTHONPATH": str(Path(__file__).parents[2] / "apps"), "DATABASE_URL": self.db.dsn(role), "VECTOR_CHANNEL_ENABLED": "false",
            "EMBED_BASE_URL": "http://127.0.0.1:1/v1", "LLM_BASE_URL": "", "EMBED_TOKENIZER_PATH": tiny_tokenizer_path(),
            "EMBED_TOKENIZER_SHA256": tiny_tokenizer_sha256(), "RAW_BUCKET": "", "ORIGINAL_STORE": f"file://{self.folder / 'original'}"}
        env |= {name: value for name, value in (("RAG_RATE_LIMIT_KEY", key), ("RAG_API_LIMITS_FILE", limits)) if value is not None}
        log = self.folder / f"{port}.log"
        with log.open("wb") as out:
            child = await asyncio.create_subprocess_exec(sys.executable, "-B", "-m", "uvicorn", target, "--host", "127.0.0.1", "--port", str(port),
                                                         env=env, stdout=out, stderr=out)
        try:
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as client, asyncio.timeout(60):
                while child.returncode is None and not await _answers(client, health):
                    await asyncio.sleep(0.1)
                yield client if child.returncode is None else None, log
        finally:
            if child.returncode is None:
                child.terminate()
            await child.wait()

    async def reason(self, app, **kw) -> str:
        """멈춘 앱이 남긴 마지막 까닭."""
        async with self.run(app, **kw) as (client, log):
            assert client is None, "떠 버림"
            return next(line for line in reversed(log.read_text(encoding="utf-8").splitlines()) if "PolicyUnavailable: " in line).partition("PolicyUnavailable: ")[2]

    async def starts(self, app, **kw) -> str:
        async with self.run(app, **kw) as (client, log):
            assert client is not None, log.read_text(encoding="utf-8")[-2000:]
            return log.read_text(encoding="utf-8")


async def _answers(client, path) -> bool:
    try:
        return (await client.get(path)).status_code == 200
    except httpx.TransportError:
        return False


@pytest.fixture
def server(tmp_path):
    def go(steps):
        async def run():
            async with isolated_db() as db:
                prepare_folder(tmp_path / "original", "original")
                await steps(Server(db, tmp_path))
        asyncio.run(run())
    return go


def test_without_a_usable_key_the_app_stops_and_says_what_to_do_and_starts_when_switched_off(server):
    async def steps(s):
        assert await asyncio.gather(*(s.reason(APP, key=key) for key in (None, "", "not-hex"))) == [rate.NO_KEY] * 3
        assert await s.db.owner.fetchval("SELECT count(*) FROM api_rate.policy") == 0  # 셀 수 없는 앱이 켜진 정책을 남기면 다른 앱이 모두 503
        assert "openssl rand -hex 32" in rate.NO_KEY and "enabled: false" in rate.NO_KEY
        assert "rate_limit.key_invalid" in await s.starts(APP, key="not-hex", limits=s.off())
        assert "rate_limit.key_invalid" not in await s.starts(PIPE, key="", limits=s.off())
    server(steps)


def test_without_the_table_both_apps_stop_and_start_when_switched_off(server):
    async def steps(s):
        await s.db.owner.execute("DROP SCHEMA api_rate CASCADE")
        assert await asyncio.gather(s.reason(APP, key=ONE), s.reason(PIPE, key=ONE)) == [rate.NO_TABLE] * 2 and "20261208_03" in rate.NO_TABLE
        for told in await asyncio.gather(s.starts(APP, limits=s.off()), s.starts(PIPE, limits=s.off())):
            assert "rate_limit.no_table" in told
    server(steps)


def test_two_apps_with_different_keys(server):
    async def steps(s):
        assert await s.reason(PIPE, key=ONE) == rate.NO_POLICY  # APP 보다 먼저 띄움
        async with s.run(APP, key=ONE) as (client, _):
            assert client is not None
            assert (await asyncio.gather(s.reason(PIPE, key=TWO), s.reason(APP, key=TWO), s.starts(PIPE, key=ONE)))[:2] == [rate.OTHER_KEY] * 2
        # 열쇠가 없어지면 두 앱 모두. 끈 파일이어도 판이 DB 보다 낮으면 꺼지지 않음
        assert await asyncio.gather(s.reason(APP), s.reason(PIPE), s.reason(APP, limits=s.off(1))) == [rate.NO_KEY] * 3
        await s.starts(APP, limits=s.off())
        await s.starts(PIPE)
        # 끈 뒤에도 지문은 남아 다른 열쇠로는 못 켬. api_limits.md 의 '열쇠 바꾸기'
        on = Path(s.off(100))
        on.write_text(on.read_text(encoding="utf-8").replace("  enabled: false\n", "  enabled: true\n"), encoding="utf-8")
        assert await s.reason(APP, key=TWO, limits=str(on)) == rate.OTHER_KEY
        async with role_pool(s.db, "rag_app") as pool:
            await pool.execute("UPDATE api_rate.policy SET key_fingerprint = NULL")
        await s.starts(APP, key=TWO, limits=str(on))
        await s.starts(PIPE, key=TWO)
    server(steps)


def test_a_file_older_than_the_published_policy_is_told(server):
    async def steps(s):
        await s.starts(APP, limits=s.off(99))
        told = await s.starts(APP, key=ONE)  # 켜진 기본 파일이 끈 판보다 낮음: 꺼진 채 돎
        assert "rate_limit.not_applied" in told and "판 99" in told
    server(steps)


async def _policy_state(db) -> tuple[int, bool]:
    row = await db.owner.fetchrow("SELECT version, (settings->>'enabled')::boolean AS enabled FROM api_rate.policy WHERE singleton")
    return row["version"], row["enabled"]


async def _wait_until_unblocked(view) -> int:
    async with asyncio.timeout(10):
        while (status := (await view(1))[0]) == 429:
            await asyncio.sleep(0.2)
    return status


def test_missing_counter_table_refuses_enabled_startup_and_preserves_disabled_policy(server):
    async def steps(s):
        await s.starts(APP, limits=s.off(1))
        await s.db.owner.execute("DROP TABLE api_rate.counter")
        assert await s.reason(APP, key=ONE) == rate.NO_COUNTER
        assert "api_rate.counter" in rate.NO_COUNTER and "20261208_03" in rate.NO_COUNTER
        assert await _policy_state(s.db) == (1, False)
        await asyncio.gather(s.starts(APP, limits=s.off()), s.starts(PIPE, limits=s.off()))
        assert "rate_limit.not_applied" in await s.starts(APP, key=ONE)
    server(steps)


def test_broken_counter_structure_refuses_enabled_startup_and_preserves_disabled_policy(server):
    async def steps(s):
        await s.starts(APP, limits=s.off(1))
        await s.db.owner.execute("ALTER TABLE api_rate.counter DROP COLUMN retain_until")
        assert await s.reason(APP, key=ONE) == rate.NO_COUNTER
        assert await _policy_state(s.db) == (1, False)
    server(steps)


def test_missing_counter_privileges_refuse_app_and_pipe_until_restored(server):
    async def steps(s):
        await s.starts(APP, limits=s.off(1))
        await s.db.owner.execute("REVOKE UPDATE ON api_rate.counter FROM rag_app")
        assert await s.reason(APP, key=ONE) == rate.NO_COUNTER
        assert await _policy_state(s.db) == (1, False)
        await s.db.owner.execute("GRANT UPDATE ON api_rate.counter TO rag_app")
        await s.db.owner.execute("REVOKE INSERT ON api_rate.counter FROM rag_pipeline")
        await s.starts(APP, key=ONE)
        assert await s.reason(PIPE, key=ONE) == rate.NO_COUNTER
        await s.db.owner.execute("GRANT INSERT ON api_rate.counter TO rag_pipeline")
        await s.starts(PIPE, key=ONE)
    server(steps)


def test_the_shipped_file_blocks_the_21st_view_of_a_minute_and_a_new_file_switches_it_off_without_a_restart(server):
    async def steps(s):
        path = s.folder / "limits.yaml"
        path.write_bytes(DEFAULT_PATH.read_bytes())
        async with s.run(APP, key=ONE, limits=str(path)) as (client, _):
            async def view(times: int) -> list[int]:
                return [(await client.get(DOCUMENT)).status_code for _ in range(times)]
            epoch = float(await s.db.owner.fetchval("SELECT EXTRACT(EPOCH FROM clock_timestamp())::double precision"))
            if epoch % 60 > 45:
                await asyncio.sleep(60 - (epoch % 60) + 0.2)
            start_epoch = float(await s.db.owner.fetchval("SELECT EXTRACT(EPOCH FROM clock_timestamp())::double precision"))
            assert await view(20) == [404] * 20 and await view(5) == [429] * 5  # 비로그인은 분당 20번(api_limits.yaml)
            end_epoch = float(await s.db.owner.fetchval("SELECT EXTRACT(EPOCH FROM clock_timestamp())::double precision"))
            assert int(start_epoch // 60) == int(end_epoch // 60)
            shown = (await client.get("/metrics")).text
            assert 'rag_rate_limit_alerts_total{kind="repeated"} 1.0' in shown and 'rag_rate_limit_alerts_total{kind="document_daily"} 0.0' in shown
            Path(s.off(9)).replace(path)
            assert await _wait_until_unblocked(view) == 404
            assert await view(2) == [404, 404]
    server(steps)


async def _wait_minute_window(db) -> float:
    epoch = float(await db.owner.fetchval("SELECT EXTRACT(EPOCH FROM clock_timestamp())::double precision"))
    if epoch % 60 > 50:
        await asyncio.sleep(60 - (epoch % 60) + 0.2)
    return float(await db.owner.fetchval("SELECT EXTRACT(EPOCH FROM clock_timestamp())::double precision"))


async def _counter_minute_count(db) -> tuple[int, str | None]:
    row = await db.owner.fetchrow(
        "SELECT count(*) AS total, min(state->'usage'->'document'->'minute'->>1) AS count FROM api_rate.counter"
    )
    return row["total"], row["count"]


async def _verify_counter_without_default(s: Server, column: str) -> None:
    await s.db.owner.execute("DELETE FROM api_rate.policy; DELETE FROM api_rate.counter")
    await s.starts(APP, limits=s.off(1))
    await s.db.owner.execute(f"ALTER TABLE api_rate.counter ALTER COLUMN {column} DROP DEFAULT")
    default = await s.db.owner.fetchval(
        "SELECT column_default FROM information_schema.columns"
        " WHERE table_schema = 'api_rate' AND table_name = 'counter' AND column_name = $1",
        column,
    )
    assert default is None
    async with s.run(APP, key=ONE) as (client, _):
        assert client is not None
        start_epoch = await _wait_minute_window(s.db)
        assert (await client.get(DOCUMENT)).status_code == 404
        assert await _counter_minute_count(s.db) == (1, "1")
        assert (await client.get(DOCUMENT)).status_code == 404
        assert await _counter_minute_count(s.db) == (1, "2")
        end_epoch = float(await s.db.owner.fetchval("SELECT EXTRACT(EPOCH FROM clock_timestamp())::double precision"))
        assert int(start_epoch // 60) == int(end_epoch // 60)


def test_counter_upsert_succeeds_when_column_defaults_are_dropped(server):
    async def steps(s):
        for column in ("state", "last_seen", "retain_until"):
            await _verify_counter_without_default(s, column)
    server(steps)
