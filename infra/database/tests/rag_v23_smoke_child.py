"""Test-only launch of the pinned app and worker entry points."""
import json
import os
import runpy
import socket
import sys
from contextlib import asynccontextmanager
from importlib import import_module
from pathlib import Path
from urllib.parse import urlsplit

HOST = "127.0.0.1"


def install_guard(ports, violations):
    def allow(event, host, port=None):
        if host == HOST and (port is None or port in ports):
            return
        with violations.open("a") as log:
            log.write(f"{event}: destination outside this smoke run\n")
        raise PermissionError("network destination outside this smoke run")

    def check(event, args):
        if event == "socket.getaddrinfo":
            host, port = args[:2]
            if port is None:
                with violations.open("a") as log:
                    log.write(f"{event}: unspecified destination port\n")
                raise PermissionError("network destination outside this smoke run")
            allow(event, host, port)
        elif event in ("socket.connect", "socket.sendto"):
            address = args[1]
            if isinstance(address, tuple):
                allow(event, *address[:2])
            else:
                allow(event, None)
        elif event in ("socket.gethostbyname", "socket.gethostbyaddr", "socket.getnameinfo"):
            host = args[0]
            allow(event, host[0] if isinstance(host, tuple) else host)

    sys.addaudithook(check)


def launch(kind, fixture_path):
    config = json.loads(Path(fixture_path).read_bytes())
    journal = Path(config["evidence"])
    install_guard(set(config["ports"].values()), journal / ("guard-probe.log" if kind == "probe" else "network-violations.log"))
    if kind == "probe":
        with socket.socket() as sock:
            try:
                sock.connect((HOST, config["denied_port"]))
            except PermissionError:
                return
        raise AssertionError("Expected the network guard to reject an unlisted port")

    import asyncpg
    from v23_transition_db import FIN, HR, identify

    identity, role = config["database"], "rag_app" if kind == "api" else "rag_pipeline"
    db_address = urlsplit(os.environ["DATABASE_URL"])
    assert (db_address.hostname, db_address.port, db_address.username, db_address.path) == (
        HOST, identity["port"], role, "/" + identity["database"])
    assert os.environ["S3_ENDPOINT_URL"] == f"http://{HOST}:{config['ports']['rustfs']}"
    assert os.environ["ACTIVE_PACKS"] == "base,it_service"

    def record(**row):
        with (journal / f"{kind}-observations.jsonl").open("a") as log:
            log.write(json.dumps({"process": os.getpid(), **row}) + "\n")

    async def observe(conn, purpose):
        row = await identify(conn, identity, role)
        backend = conn.get_server_pid()
        assert await conn.fetchval("SELECT current_setting('application_name')") == f"smoke-{kind}-{purpose}"
        record(connection=purpose, backend=backend, **row)
        if purpose == "queue":
            seen = False

            def observed_query(query):
                nonlocal seen
                if not seen and query.exception is None and "FOR UPDATE OF j SKIP LOCKED" in query.query:
                    seen = True
                    record(query="claim", connection=purpose, backend=backend)

            conn.add_query_logger(observed_query)

    create_pool = asyncpg.create_pool

    def pool(*args, **kwargs):
        assert "init" not in kwargs
        kwargs["server_settings"] = {**kwargs.get("server_settings", {}), "application_name": f"smoke-{kind}-pool"}

        async def initialize(conn):
            await observe(conn, "pool")

        return create_pool(*args, init=initialize, **kwargs)

    asyncpg.create_pool = pool
    if kind == "worker":
        original_connect = asyncpg.connect

        async def connect(*args, **kwargs):
            kwargs["server_settings"] = {**kwargs.get("server_settings", {}), "application_name": "smoke-worker-queue"}
            conn = await original_connect(*args, **kwargs)
            try:
                await observe(conn, "queue")
            except BaseException:
                await conn.close()
                raise
            return conn

        asyncpg.connect = connect
        runpy.run_module("rag_pipeline.worker", run_name="__main__")
        return

    import uvicorn
    from fastapi import Request
    from rag_shared.auth_context import AuthContext, get_auth_context
    from datetime import UTC, datetime

    module = "rag_api.main" if kind == "api" else "rag_pipeline.main"
    app = import_module(module).app

    async def authenticate(request: Request):
        for_hr = request.headers.get("x-smoke-actor") == "hr"
        return AuthContext(principal_type="user", user_id=HR if for_hr else FIN, dept_code="HR" if for_hr else "FIN",
                           role="DEPT_MANAGER", status="ACTIVE", active_pack=app.state.active_pack, snapshot_at=datetime.now(UTC))

    app.dependency_overrides[get_auth_context] = authenticate
    lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def observed_lifespan(app):
        async with lifespan(app):
            assert app.state.active_pack == "it_service"
            record(active_pack=app.state.active_pack)
            yield

    app.router.lifespan_context = observed_lifespan
    server = uvicorn.Server(uvicorn.Config(app, host=HOST, port=config["ports"][kind], loop="asyncio",
                                           lifespan="on", access_log=False, timeout_graceful_shutdown=5))
    with socket.socket(fileno=config["http_fd"]) as listener:
        server.run(sockets=[listener])
    if not server.started:
        raise SystemExit(3)  # uvicorn.run uses the same startup failure exit code.


if __name__ == "__main__":
    launch(*sys.argv[1:])
