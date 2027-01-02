"""캡처로 묻기를 실제 PG · `rag_app` 으로: 떠 있는 서버(uvicorn)의 디스크와 로그, 본문을 다 받기 전의 답, 설정, 호출 한도."""
import asyncio
import json
import os
import re
import socket
import subprocess
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
import yaml
from reading_server import certificate, jpeg, needs, png, reading_server
from test_api_policy_settings import POLICIES_URL, _policy_audits, _resolver
from test_api_rate_limits import http, isolated_db, sample
from test_api_settings import _base_app_env, _seed_base

from rag_api import main as api_main
from rag_shared.policy_settings import DEFAULTS
from rag_shared.rate_settings import KEY_ENV, startup_settings

URL, QA, SEARCH = "/api/v1/capture/text", "/api/v1/qa/answers", "/api/v1/search/documents"
STAFF = {"x-actor": "ACTIVE", "content-type": "image/png"}
MARK = "유출표시-갑을병"
BIG = png(1000, 1000, os.urandom(3_000_000))
TESTS = Path(__file__).parents[1]
# 명령(lsof · openssl)을 찾기 전에 봄: DB 가 없는 실행기에는 그 명령이 없어도 실패가 아님
on_database = pytest.mark.skipif(not (os.environ.get("RAG_TEST_DATABASE_URL") and os.environ.get("RAG_INIT_SQL")), reason="RAG_TEST_DATABASE_URL·RAG_INIT_SQL 이 없음")


class Running:
    def __init__(self, process, port: int, folder: Path):
        self.process, self.port, self.folder = process, port, folder
        self.client = httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=30)

    def files(self) -> set[str]:
        return {str(path) for path in self.folder.rglob("*")}

    def open_files(self) -> list[str]:
        """프로세스가 연 보통 파일(지운 임시 파일도). 라이브러리와 로그는 뺌."""
        listed = subprocess.run(["lsof", "-nP", "-a", "-p", str(self.process.pid), "-d", "0-9999", "-Ftn"], capture_output=True, text=True).stdout
        names = re.findall(r"^tREG\nn(.*)$", listed, re.M)
        assert any(name.endswith("app.out") for name in names), listed  # 목록이 정말 나왔는지
        return [name for name in names if not name.endswith((".out", ".err", ".so", ".dylib", ".pem"))]

    def said(self) -> str:
        return "".join((self.folder.parent / name).read_text(encoding="utf-8") for name in ("app.out", "app.err"))


@asynccontextmanager
async def running(tmp_path, **env):
    """uvicorn 으로 띄운 서버. 작업 폴더와 임시 폴더는 빈 폴더 하나."""
    async with isolated_db() as db:
        await _seed_base(db.owner)
        await db.owner.execute(
            "INSERT INTO user_account (user_id, login_id, name, requested_dept_code, dept_code, role, status, approved_at)"
            " VALUES ('00000000-0000-0000-0000-000000000001', 'cap-active', 'cap-active', 'FIN', 'FIN', 'employee', 'active', now())"
            " ON CONFLICT (user_id) DO NOTHING"
        )
        folder = tmp_path / "server"
        folder.mkdir()
        with socket.socket() as free:
            free.bind(("127.0.0.1", 0))
            port = free.getsockname()[1]
        env = {**{k: v for k, v in os.environ.items() if not k.startswith(("TEXT_READING", "LLM_"))}, **_base_app_env(db.dsn("rag_app")), "PYTHONPATH": f"{TESTS.parent / 'apps'}:{TESTS}",
               "PYTHONDONTWRITEBYTECODE": "1", "TMPDIR": str(folder), "TEXT_READING_TIMEOUT_S": "3", **env}
        with open(tmp_path / "app.out", "w") as out, open(tmp_path / "app.err", "w") as err:
            process = subprocess.Popen([sys.executable, "-m", "uvicorn", "capture_app:app", "--host", "127.0.0.1", "--port", str(port)], cwd=folder, env=env, stdout=out, stderr=err)
        server = Running(process, port, folder)
        try:
            async with asyncio.timeout(30):
                while True:
                    try:
                        server.client.get("/health")
                        break
                    except httpx.TransportError:
                        assert process.poll() is None, server.said()
                        await asyncio.sleep(0.1)
            yield server, db
        finally:
            server.client.close()
            process.terminate()
            process.wait(15)


def send(server, body=BIG, **more):
    return server.client.post(URL, content=body, headers=STAFF | more)


@on_database
def test_the_picture_and_its_text_stay_out_of_disk_and_logs(tmp_path):
    needs("lsof")

    async def run():
        with reading_server() as reader:
            async with running(tmp_path, TEXT_READING_ORIGIN=reader.url) as (server, db):
                tables = "SELECT relname, n FROM (SELECT relname, (xpath('/row/n/text()', query_to_xml(format('SELECT count(*) AS n FROM public.%I', relname), true, true, '')))[1]::text AS n" \
                         " FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relkind IN ('r', 'p')) t ORDER BY relname"
                rows = await db.owner.fetch(tables)
                before = server.files()
                reader.says(MARK, "ERR-403 " + MARK)
                reader.go.clear()
                asked = asyncio.create_task(asyncio.to_thread(send, server))
                assert await asyncio.to_thread(reader.arrived.wait, 10)
                assert server.open_files() == [] and server.files() == before  # 읽는 동안
                reader.go.set()
                response = await asked
                assert response.status_code == 200, response.text
                assert response.json()["lines"] == [MARK, "ERR-403 " + MARK] and response.json()["error_codes"] == [{"code": "ERR-403", "line": 1}]
                assert reader.pictures == [BIG]

                for wrong in (MARK, json.dumps({"errorMsg": MARK}, ensure_ascii=False), json.dumps({"result": {"ocrResults": [MARK]}}, ensure_ascii=False)):  # 틀린 모양의 답
                    reader.answer = wrong.encode()
                    assert send(server).status_code == 503
                reader.says("짝없음 " + MARK)
                reader.answer = reader.answer.replace("짝없음".encode(), b"\\ud800")
                assert send(server).json()["lines"] == [MARK]
                assert send(server, MARK.encode()).status_code == 422
                assert server.files() == before and server.open_files() == []
                said = server.said()
                assert MARK not in said and "\\uc720\\ucd9c" not in said and "Traceback" not in said
                failed = [json.loads(line) for line in said.splitlines() if '"capture.failed"' in line]
                assert [line["code"] for line in failed] == ["BAD_ANSWER"] * 3 and all(line["trace_id"].startswith("cap-") for line in failed)
                assert await db.owner.fetch(tables) == rows  # DB 에도 감사에도
    asyncio.run(run())


def _begin(server, actor: str | None) -> socket.socket:
    """3MB 를 보낸다고 하고 1KB 만 보냄."""
    link = socket.create_connection(("127.0.0.1", server.port), timeout=10)
    who = f"x-actor: {actor}\r\n" if actor else ""
    link.sendall(f"POST {URL} HTTP/1.1\r\nHost: x\r\nContent-Type: image/png\r\nContent-Length: {len(BIG)}\r\n{who}\r\n".encode() + BIG[:1024])
    return link


def _early(server, *, actor: str | None) -> tuple[bytes, float]:
    with _begin(server, actor) as link:
        started = time.monotonic()
        return link.recv(65536), time.monotonic() - started


def test_who_may_not_ask_is_told_before_the_picture_is_sent(tmp_path):
    async def run():
        with reading_server() as reader:
            async with running(tmp_path, TEXT_READING_ORIGIN=reader.url, TEXT_READING_TIMEOUT_S="1") as (server, _):
                for actor, status in ((None, b" 401 "), ("PENDING", b" 403 "), ("REJECTED", b" 403 ")):
                    answer, waited = await asyncio.to_thread(_early, server, actor=actor)
                    assert status in answer.split(b"\r\n")[0] and waited < 0.8
                answer, waited = await asyncio.to_thread(_early, server, actor="ACTIVE")  # 승인된 사람은 그림을 기다림
                assert b" 503 " in answer.split(b"\r\n")[0] and waited >= 0.9
                assert reader.received == []
    asyncio.run(run())


def test_someone_who_stops_sending_leaves_nothing_behind(tmp_path):
    """한 사람이 한 번에 하나, 읽을 자리도 하나인 서버에서 보내다 끊음. 그 사람도 다른 사람도 바로 이어서 씀."""
    async def run():
        with reading_server() as reader:
            reader.says("줄")
            async with running(tmp_path, TEXT_READING_ORIGIN=reader.url, TEXT_READING_TIMEOUT_S="8", TEXT_READING_MAX_CONCURRENCY="1") as (server, _):
                def count(outcome):
                    return f'rag_capture_total{{outcome="{outcome}"}} 1.0' in server.client.get("/metrics").text

                async def until(true):
                    async with asyncio.timeout(4):  # 받는 시간의 끝(8초)보다 먼저
                        while not true():
                            await asyncio.sleep(0.05)
                link = _begin(server, "ACTIVE")
                await until(lambda: send(server, png()).status_code == 429)  # 앞의 것을 받는 중
                link.close()
                await until(lambda: count("NOT_RECEIVED"))
                assert send(server, png()).status_code == 200
                assert send(server, png(), **{"x-person": "2"}).status_code == 200

                started = time.monotonic()
                assert send(server, jpeg(before=b"\xff" * 5_000_000), **{"content-type": "image/jpeg"}).status_code == 422
                assert time.monotonic() - started < 5
                assert "Traceback" not in server.said() and '"request.error"' not in server.said()
    asyncio.run(run())


@on_database
def test_a_broken_reading_server_stops_only_this(tmp_path):
    company, stranger = certificate(tmp_path, "company"), certificate(tmp_path, "stranger")

    async def run():
        with reading_server(cert=company) as reader, reading_server() as elsewhere:
            async with running(tmp_path, TEXT_READING_ORIGIN=reader.url, TEXT_READING_CA_FILE=company[0], TEXT_READING_TIMEOUT_S="1") as (server, _):
                def others_work():
                    assert server.client.post(SEARCH, json={"query": "출장비"}).status_code == 200
                    assert server.client.post(QA, json={"question": "출장비 기준"}, headers={"x-actor": "ACTIVE"}).status_code == 200
                reader.says("줄")
                assert send(server).json()["lines"] == ["줄"]
                assert send(server, png(body=b"x" * 5_242_880)).status_code == 413
                assert send(server, b"%PDF-1.7").status_code == 422
                reader.status, reader.headers = 307, {"Location": elsewhere.url + "/read"}
                assert send(server).status_code == 503 and elsewhere.received == []
                reader.status, reader.headers = 200, {}
                reader.go.clear()
                assert send(server).status_code == 503  # 늦음
                others_work()
                reader.go.set()
                metrics = server.client.get("/metrics").text
                for outcome, count in (("read", 1), ("NOT_AN_IMAGE", 1), ("REFUSED", 1), ("TIMEOUT", 1)):
                    assert f'rag_capture_total{{outcome="{outcome}"}} {count}.0' in metrics
            (tmp_path / "server").rename(tmp_path / "first")
        with reading_server(cert=stranger) as reader:
            async with running(tmp_path, TEXT_READING_ORIGIN=reader.url, TEXT_READING_CA_FILE=company[0]) as (server, _):
                assert send(server).status_code == 503 and reader.received == []  # 회사 인증서가 아님
                assert server.client.get("/api/v1/ui/context", headers=STAFF).json()["capture"]["available"] is True
    asyncio.run(run())


def test_without_an_address_the_server_runs_and_the_feature_is_off(tmp_path):
    async def run():
        async with running(tmp_path, TEXT_READING_ORIGIN="") as (server, _):
            assert send(server).status_code == 404
            assert server.client.get("/api/v1/ui/context", headers=STAFF).json()["capture"]["available"] is False
            [started] = [json.loads(line) for line in server.said().splitlines() if '"startup.text_reading"' in line]
            assert "꺼짐" in started["msg"]
    asyncio.run(run())


def test_a_misspelled_address_stops_the_start(monkeypatch):
    for name, value in {**_base_app_env("postgresql://nobody@127.0.0.1:1/none"), "TEXT_READING_ORIGIN": "http://reader.example.com"}.items():
        monkeypatch.setenv(name, value)

    async def run():
        app = api_main.create_app()
        with pytest.raises(ValueError, match="TEXT_READING_ORIGIN"):  # DB 에 붙기 전
            async with app.router.lifespan_context(app):
                pass
    asyncio.run(run())


def test_the_company_changes_it_without_a_restart(monkeypatch):
    async def run():
        with reading_server() as reader:
            async with isolated_db() as db:
                await _seed_base(db.owner)
                for name, value in {**_base_app_env(db.dsn("rag_app")), "SETTINGS_REFRESH_S": "60", "TEXT_READING_ORIGIN": reader.url}.items():
                    monkeypatch.setenv(name, value)
                app = api_main.create_app(auth_resolver=_resolver())
                async with app.router.lifespan_context(app), http(app) as client:
                    reader.says("HR_7 과 ERR-403")
                    admin, version, picture = {"x-actor": "admin"}, 0, png(body=b"x" * 200_000)

                    async def put(status=200, **changes):
                        nonlocal version
                        saved = await client.put(f"{POLICIES_URL}/capture", headers=admin, json={"version": version, "reason": "캡처 설정", "value": DEFAULTS["capture"].model_dump(mode="json") | changes})
                        assert saved.status_code == status, saved.text
                        version = saved.json()["version"] if status == 200 else version

                    async def ask():
                        return await client.post(URL, content=picture, headers={"x-actor": "admin", "content-type": "image/png"})
                    assert [c["code"] for c in (await ask()).json()["error_codes"]] == ["ERR-403"]
                    await put(code_prefixes=["HR_"])
                    assert [c["code"] for c in (await ask()).json()["error_codes"]] == ["HR_7"]
                    await put(max_bytes=100_000)
                    assert (await ask()).status_code == 413
                    await put(enabled=False)
                    assert (await ask()).status_code == 404
                    for wrong in ({"max_bytes": 10_485_761}, {"code_prefixes": ["(E+)+"]}, {"typo": 1}):
                        await put(422, **wrong)
                    assert len(await _policy_audits(db.owner)) == 3
    asyncio.run(run())


def test_a_capture_counts_as_one_answer(monkeypatch, tmp_path):
    limits = tmp_path / "limits.yaml"
    limits.write_text(yaml.safe_dump(sample(burst=2, day=2).model_dump(mode="json")))

    async def run():
        with reading_server() as reader:
            async with isolated_db() as db:
                await _seed_base(db.owner)
                for name, value in {**_base_app_env(db.dsn("rag_app")), "TEXT_READING_ORIGIN": reader.url, "RAG_API_LIMITS_FILE": str(limits), KEY_ENV: "ab" * 32}.items():
                    monkeypatch.setenv(name, value)
                startup_settings.cache_clear()
                app = api_main.create_app(auth_resolver=_resolver())
                async with app.router.lifespan_context(app), http(app) as client:
                    who = {"x-actor": "admin"}
                    ask = lambda body=png(), kind="image/png": client.post(URL, content=body, headers=who | {"content-type": kind})
                    assert (await ask(kind="image/webp")).status_code == 422  # 세지 않음
                    assert (await ask()).status_code == 200
                    assert (await client.post(QA, json={"question": "출장비 기준"}, headers=who)).status_code == 200
                    refused = await ask()
                    assert refused.status_code == 429 and int(refused.headers["retry-after"]) >= 1
                    assert len(reader.received) == 1
                    assert set(json.loads(await db.owner.fetchval("SELECT settings FROM api_rate.policy"))["features"]) == {"search", "archive", "feedback", "qa", "document", "upload"}
    try:
        asyncio.run(run())
    finally:
        startup_settings.cache_clear()
