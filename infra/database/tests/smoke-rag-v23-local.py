"""Run the pinned v2.3 apps, worker, PostgreSQL and RustFS in a disposable local smoke."""
import argparse
import asyncio
import base64
import hashlib
import io
import json
import os
import runpy
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
from contextlib import ExitStack, suppress
from datetime import datetime
from pathlib import Path, PurePosixPath
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import asyncpg
import boto3
import httpx
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from rag_v23_smoke_runtime import HOST, StopRequested, postgres, termination_signals

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
BASE = "0d0b7b3d8aa0ee450f856b497b33c3712f1d7aef"
FIXTURE = "c5dae11a18b6021c1631ce4fa7f21ab09860df94"
D1 = "infra/database/migrations/20261203_01_api_rate_limits.sql"
TOKENIZER_SHA = "bed0c218bf2a85500014ecadb69d0f83c94b30526235f4bf2cac6d5c40bb5ced"
IMAGE = "rustfs/rustfs:1.0.6"
KST = ZoneInfo("Asia/Seoul")
DOC = "IT-FIN-990"
TITLE = "출장비 정산 기준"
QUERY = "출장비 정산 기준"
UPLOAD = "/admin/v1/ingestion/uploads"
SEARCH = "/api/v1/search/documents"
QA = "/api/v1/qa/answers"
DOCUMENT = f"/api/v1/documents/{DOC}"
WARNING = ["WARN:UNKNOWN_KEY:redacted"]
SOURCE = f"""---
doc_id: {DOC}
title: {TITLE}
doc_type: official_policy
source_tier: 1
knowledge_pack: it_service
dept_owner: FIN
allowed_depts: [FIN]
effective_from: "2020-01-01"
fixture_unknown_key: synthetic
---
# {TITLE}

## 제1조 (출장비 정산)
출장비 정산은 출장 종료 후 5일 안에 처리합니다. 영수증을 정산 신청에 첨부합니다.
""".encode()

# Narrow the pinned transition fixture to the routes executed by this smoke.
GRANTS = """
GRANT SELECT ON department,document,document_version,chunk,ontology_concept,ontology_relation_type,
    knowledge_assertion,law_reference,law_chunk TO rag_app;
GRANT SELECT (dept_code,is_active) ON department TO rag_pipeline;
GRANT SELECT ON document,document_version,chunk,ontology_concept,knowledge_assertion,
    document_intake,pipeline_job,pipeline_job_result TO rag_pipeline;
GRANT INSERT ON document,document_version,chunk,knowledge_assertion,document_intake,
    pipeline_job,pipeline_job_result TO rag_pipeline;
GRANT INSERT (action,actor_user_id,target_user_id,detail_json,ip_address),
    SELECT (log_id) ON auth_audit_log TO rag_app,rag_pipeline;
GRANT UPDATE,DELETE ON pipeline_job TO rag_pipeline;
GRANT UPDATE (current_version_id,title,doc_type,source_tier,knowledge_pack,classification_method,sync_quarter,
    is_abandoned,abandoned_at) ON document TO rag_pipeline;
GRANT UPDATE (version_status,effective_to) ON document_version TO rag_pipeline;
"""


def cli():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--v23-sql", required=True, type=Path)
    parser.add_argument("--pg-bin", required=True, type=Path)
    parser.add_argument("--pg-library", type=Path)
    parser.add_argument("--tokenizer", required=True, type=Path)
    parser.add_argument("--docker", default=shutil.which("docker"), type=Path)
    parser.add_argument("--docker-socket", default=Path.home() / ".docker/run/docker.sock", type=Path)
    parser.add_argument("--artifacts", required=True, type=Path, help="A new directory for evidence")
    parser.add_argument("--case", choices=("success", "startup-failure", "both"), default="both")
    return parser.parse_args()


def dump(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, default=str) + "\n")


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def git(*args, input_data=None):
    return subprocess.check_output(
        ["/usr/bin/git", "--no-replace-objects", "-C", str(ROOT), *args], input=input_data,
        env={"PATH": os.defpath, "GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0",
             "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}, timeout=10,
    )


def extract_git(commit, root, *paths):
    """Read raw blobs rather than a checkout, index, or attribute-filtered archive."""
    entries = []
    for entry in git("ls-tree", "-rz", commit, "--", *paths).split(b"\0"):
        if not entry:
            continue
        fields, name = entry.split(b"\t", 1)
        mode, kind, oid = fields.split()
        name = name.decode()
        path = PurePosixPath(name)
        if (kind != b"blob" or mode not in (b"100644", b"100755") or path.is_absolute() or ".." in path.parts
                or name != str(path) or not any(name == selected or name.startswith(selected + "/") for selected in paths)):
            raise ValueError(f"Unsupported Git fixture entry: {name}")
        entries.append((root / path, oid))
    assert all(any(file == root / p or root / p in file.parents for file, _ in entries) for p in paths), paths
    raw = git("cat-file", "--batch", input_data=b"".join(oid + b"\n" for _, oid in entries))
    with io.BytesIO(raw) as blobs:
        for path, expected in entries:
            oid, kind, size = blobs.readline().split()
            assert (oid, kind) == (expected, b"blob")
            body = blobs.read(int(size))
            assert len(body) == int(size) and blobs.read(1) == b"\n"
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("xb") as file:
                file.write(body)
        assert not blobs.read(1)
    return len(entries)


def fixtures(runtime):
    helpers = runtime / "infra/database/tests"
    extract_git(FIXTURE, runtime, *(f"infra/database/tests/{name}" for name in (
        "verify-rag-v23-transition.py", "v23_transition_io.py", "v23_transition_db.py",
    )))
    sys.path[:0] = [str(helpers), str(runtime / "tests")]
    return helpers, runpy.run_path(str(helpers / "verify-rag-v23-transition.py"))


class Docker:
    def __init__(self, args, env, name, cleanup):
        self.command = [str(args.docker.resolve(strict=True)), "--host", f"unix://{args.docker_socket}"]
        self.env, self.name, self.cleanup = env, name, cleanup

    def call(self, *args, check=True):
        return subprocess.run(self.command + list(args), env=self.env, check=check, text=True, capture_output=True,
                              start_new_session=True, timeout=25)

    def inspect(self, kind):
        result = self.call(kind, "inspect", self.name, check=False)
        if result.returncode:
            detail = result.stderr.casefold()
            if "no such" not in detail and "not found" not in detail:
                result.check_returncode()
            return None
        info, = json.loads(result.stdout)
        return info

    def remove(self, kind):
        if info := self.inspect(kind):
            labels = info["Config"]["Labels"] if kind == "container" else info["Labels"]
            if (labels or {}).get("rag.local.smoke") != self.name:
                raise RuntimeError(f"Refuse to remove unowned Docker {kind}")
            self.call(kind, "rm", *({"container": ["-f", "-v"]}.get(kind, [])), self.name)
        assert self.inspect(kind) is None, f"Docker {kind} still present"
        self.cleanup[kind] = "absent"

    def start(self, stack, evidence, stop):
        image = self.call("image", "inspect", IMAGE, "--format", "{{.Id}}").stdout.strip()
        label = f"rag.local.smoke={self.name}"
        for kind in ("network", "volume", "container"):
            assert self.inspect(kind) is None, f"Docker {kind} exists before run"
        stack.callback(self.remove, "network")
        self.call("network", "create", "--label", label, self.name)
        stop()
        stack.callback(self.remove, "volume")
        self.call("volume", "create", "--label", label, self.name)
        stop()
        stack.callback(self.remove, "container")
        cid = self.call(
            "run", "--detach", "--pull=never", "--name", self.name, "--label", label,
            "--network", self.name, "--publish", f"{HOST}::9000",
            "--mount", f"type=volume,source={self.name},target=/data",
            "--env", "RUSTFS_ACCESS_KEY", "--env", "RUSTFS_SECRET_KEY", "--env", "RUSTFS_CONSOLE_ENABLE=false", image,
        ).stdout.strip()
        network = self.inspect("network")
        assert set(network["Containers"]) == {cid}
        info = self.inspect("container")
        assert info["Image"] == image and info["State"]["Running"]
        assert [(mount["Name"], mount["Destination"]) for mount in info["Mounts"]] == [(self.name, "/data")]
        exposed = info["NetworkSettings"]["Ports"]
        assert {key for key, value in exposed.items() if value} == {"9000/tcp"}
        binding, = exposed["9000/tcp"]
        assert binding["HostIp"] == HOST
        port = int(binding["HostPort"])
        dump(evidence / "rustfs-runtime.json", {"image": image, "container": cid, "network": self.name, "volume": self.name, "port": port})
        return port


def launch(stack, kind, fixture, env, evidence, processes, runtime, stop_requested, listener=None):
    config = evidence / f"{kind}-fixture.json"
    dump(config, fixture | {"http_fd": listener.fileno() if listener else None})
    with (evidence / f"{kind}.log").open("w") as log:
        proc = subprocess.Popen(
            [sys.executable, "-B", str(HERE / "rag_v23_smoke_child.py"), kind, str(config)],
            cwd=runtime, env=env, stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
            pass_fds=(listener.fileno(),) if listener else (),
        )

    def stop():
        if proc.poll() is None:
            with suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGTERM)
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                with suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                proc.wait(timeout=5)

    stack.callback(stop)
    processes[kind] = proc
    if listener:
        listener.close()
    stop_requested()
    return proc


async def ready(http, proc):
    async with asyncio.timeout(15):
        while proc.poll() is None:
            try:
                response = await http.get("/openapi.json", timeout=0.5)
                response.raise_for_status()
                return response.json()
            except (httpx.ConnectError, httpx.ReadError, httpx.TimeoutException):
                await asyncio.sleep(0.1)
    raise RuntimeError(f"HTTP application exited during startup ({proc.returncode})")


async def audit_one(owner, action, trace, actor):
    assert trace
    async with asyncio.timeout(5):
        while True:
            rows = await owner.fetch("""
                SELECT actor_user_id, ip_address AS ip, detail_json FROM auth_audit_log
                WHERE action=$1 AND detail_json->>'trace_id'=$2
            """, action, trace)
            if rows:
                row, = rows
                assert row["actor_user_id"] == actor and row["ip"] == HOST
                return {"action": action, "trace_id": trace, "actor": str(actor), "ip": row["ip"], "detail": json.loads(row["detail_json"])}
            await asyncio.sleep(0.1)


async def flow(clients, schemas, start_worker, owner, s3, bucket, evidence, actor):
    from openapi_check import problems, sse_items

    api, pipeline = clients
    api_spec, pipe_spec = schemas
    checked = []

    def check(label, response, status, spec):
        assert response.status_code == status, (label, response.status_code, response.text)
        found = problems(spec, response.request.method, response.request.url.path, status,
                         response.headers["content-type"], response.content, response.headers)
        assert not found, (label, found)
        checked.append(label)
        return response.json()

    accepted = check("upload", await pipeline.post(
        UPLOAD, files={"file": ("fixture.md", SOURCE)}, data={"mode": "new", "doc_id": DOC}), 202, pipe_spec)
    assert accepted["status"] == "accepted" and accepted["doc_id"] == DOC and accepted["warnings"] == WARNING
    job_id = UUID(accepted["job_id"])
    status_url, events_url = f"{UPLOAD}/{job_id}", f"{UPLOAD}/{job_id}/events"
    assert (status_url, events_url) == (accepted["status_url"], accepted["events_url"])
    waiting = check("job_before_worker", await pipeline.get(status_url), 200, pipe_spec)
    assert waiting["status"] == "accepted" and waiting["warnings"] == WARNING
    assert waiting["trace_id"] == accepted["trace_id"]
    row = await owner.fetchrow("""
        SELECT i.intake_id,i.object_uri,i.object_version_id,i.file_hash,i.warnings,i.uploaded_by,i.trace_id
        FROM document_intake i JOIN pipeline_job j USING (intake_id)
        WHERE j.job_id=$1 AND i.doc_lineage_key=$2
    """, job_id, DOC)
    key = f"{DOC}.md"
    assert row and row["object_uri"] == f"s3://{bucket}/{key}" and row["uploaded_by"] == actor
    assert row["trace_id"] == accepted["trace_id"] and row["warnings"] == WARNING
    object_version = row["object_version_id"]
    assert object_version and object_version != "null"
    saved = await asyncio.to_thread(s3.get_object, Bucket=bucket, Key=key, VersionId=object_version, ChecksumMode="ENABLED")
    with saved["Body"] as body:
        saved_bytes = await asyncio.to_thread(body.read)
    digest = hashlib.sha256(saved_bytes)
    assert saved_bytes == SOURCE and row["file_hash"] == digest.hexdigest() and saved["VersionId"] == object_version
    assert saved["Metadata"]["intake_id"] == str(row["intake_id"]) and saved["Metadata"]["uploaded_by"] == str(actor)
    checksum = saved.get("ChecksumSHA256")
    assert checksum == base64.b64encode(digest.digest()).decode()
    uploaded = await audit_one(owner, "doc_upload", accepted["trace_id"], actor)
    assert {k: uploaded["detail"][k] for k in ("doc_id", "intake_id", "object_version", "sha256")} == {
        "doc_id": DOC, "intake_id": str(row["intake_id"]), "object_version": object_version, "sha256": digest.hexdigest()}

    lines, worker_started = [], False
    async with asyncio.timeout(30), pipeline.stream("GET", events_url) as stream:
        assert stream.status_code == 200
        assert stream.headers["Cache-Control"] == "no-cache" and stream.headers["X-Accel-Buffering"] == "no"
        async for line in stream.aiter_lines():
            lines.append(line)
            if not worker_started and not line and (items := sse_items("\n".join(lines))):
                assert items[0]["event"] == "status" and json.loads(items[0]["data"]) == waiting
                start_worker()
                worker_started = True
    full_sse = "\n".join(lines).encode()
    assert not problems(pipe_spec, "GET", events_url, 200, stream.headers["content-type"], full_sse, stream.headers)
    events = [json.loads(item["data"]) for item in sse_items(full_sse.decode())]
    assert len(events) >= 2 and all(event["warnings"] == WARNING and event["trace_id"] == accepted["trace_id"] for event in events)
    checked.append("job_sse")
    final = check("job_published", await pipeline.get(status_url), 200, pipe_spec)
    assert final == events[-1] and final["status"] == "published" and not final["errors"]
    version_id = UUID(final["version_id"])
    published = await owner.fetchrow("""
        SELECT r.outcome,r.version_id,r.intake_id, d.current_version_id,v.source_intake_id,v.version_status,v.doc_version,
               (SELECT count(*) FROM chunk c WHERE c.version_id=v.version_id) AS chunks
        FROM pipeline_job_result r JOIN document d ON d.doc_id=r.doc_lineage_key
        JOIN document_version v ON v.version_id=r.version_id
        WHERE r.job_id=$1 AND d.doc_id=$2
    """, job_id, DOC)
    assert published and tuple(published.values())[:-1] == (
        "done", version_id, row["intake_id"], version_id, row["intake_id"], "active", final["doc_version"])
    assert published["chunks"] > 0 and not await owner.fetchval("SELECT EXISTS(SELECT 1 FROM pipeline_job WHERE job_id=$1)", job_id)

    found = check("search", await api.post(SEARCH, json={"query": QUERY}), 200, api_spec)
    assert any(hit["doc_id"] == DOC and hit["version_id"] == str(version_id) for hit in found["documents"])
    opened = check("document", await api.get(DOCUMENT), 200, api_spec)
    assert (opened["doc_id"], opened["version_id"], opened["doc_version"], opened["is_current"]) == (
        DOC, str(version_id), final["doc_version"], True)
    assert "영수증을 정산 신청에 첨부" in opened["body"]
    viewed = await audit_one(owner, "doc_view", opened["trace_id"], actor)
    assert {k: viewed["detail"][k] for k in ("doc_id", "version_id", "via")} == {
        "doc_id": DOC, "version_id": str(version_id), "via": "current"}
    assert accepted["trace_id"] != opened["trace_id"]

    answer = check("qa", await api.post(QA, json={"question": f"{QUERY}은?"}), 200, api_spec)
    assert answer["result"] == "answered"
    assert any(item["doc_id"] == DOC and item["version_id"] == str(version_id) for item in answer["evidence"])
    hr = {"x-smoke-actor": "hr"}
    hidden = check("unauthorized_search", await api.post(SEARCH, json={"query": QUERY}, headers=hr), 200, api_spec)
    assert DOC not in json.dumps(hidden, ensure_ascii=False) and TITLE not in json.dumps(hidden, ensure_ascii=False)
    denied = check("unauthorized_document", await api.get(DOCUMENT, headers=hr), 404, api_spec)
    assert denied["error"]["code"] == "NOT_FOUND" and DOC not in json.dumps(denied, ensure_ascii=False)
    assert await owner.fetchval("""
        SELECT count(*) FROM auth_audit_log
        WHERE (action,detail_json->>'trace_id') IN (('doc_upload',$1), ('doc_view',$2))
    """, accepted["trace_id"], opened["trace_id"]) == 2
    dump(evidence / "http-db-s3.json", {
        "http_checked_against_openapi": checked, "upload": accepted, "before_worker": waiting, "after_worker": final,
        "sse_statuses": [item["status"] for item in events], "intake": dict(row), "published": dict(published),
        "object": {"bucket": bucket, "key": key, "version": object_version, "sha256": digest.hexdigest(), "rustfs_checksum_sha256": checksum},
        "request_audits": [uploaded, viewed], "search_version": str(version_id), "raw_version": opened["version_id"],
        "qa_result": answer["result"], "unauthorized_document_status": 404,
    })


async def prepare(verify, db, port, system_id, ddl, d1, grants, evidence):
    admin = await asyncpg.connect(db.dsn(port, "postgres"))
    try:
        assert await admin.fetchval("SELECT system_identifier::text FROM pg_control_system()") == system_id
        assert await admin.fetchval("SHOW server_version_num") == "170012", "Use the pinned PostgreSQL 17.12 fixture"
        for role in db.ROLES:
            await admin.execute(f"CREATE ROLE {role} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS")
        owner, identity = await verify["create_database"](admin, "smoke_v23", port, ddl)
    finally:
        await admin.close()
    try:
        received = await db.privileges(owner)
        functions = received["functions"]
        assert {row["name"] for row in functions} == db.FUNCTION_ROLES.keys() - {"purge_expired_counters"}
        for row in functions:
            assert row["owner"] == "postgres" and row["settings"] == ["search_path=public, pg_temp"], row
            signature = row["signature"]
            await owner.execute(f"REVOKE EXECUTE ON FUNCTION {signature} FROM PUBLIC, {', '.join(db.ROLES)}")
            if roles := db.FUNCTION_ROLES[row["name"]]:
                await owner.execute(f"GRANT EXECUTE ON FUNCTION {signature} TO {', '.join(roles)}")
        await owner.execute(grants)
        await owner.execute(d1.read_text())
        applied = await db.privileges(owner)
        db.require_restricted(applied["functions"])
        await db.check_layout(owner)
        identities = [dict(row) for row in await owner.fetch("""
            SELECT rolname,rolsuper,rolcreatedb,rolcreaterole,rolreplication,rolbypassrls
            FROM pg_roles WHERE rolname IN ('rag_app','rag_pipeline') ORDER BY rolname
        """)]
        assert len(identities) == 2 and all(not any(list(role.values())[1:]) for role in identities)
        login = await asyncpg.connect(db.dsn(port, "smoke_v23", "rag_app"))
        try:
            password_check = await db.sqlstate(login.fetch("SELECT password_hash FROM user_account"), "42501")
        finally:
            await login.close()
        await owner.executemany("""
            INSERT INTO user_account(user_id,login_id,name,requested_dept_code,dept_code,role,status,approved_at)
            VALUES($1,$2,$2,$3,$3,'dept_manager','active',now())
        """, [(db.FIN, "smoke-fin", "FIN"), (db.HR, "smoke-hr", "HR")])
        dump(evidence / "database.json", {
            "instance": system_id, "database": identity, "received_v23": received, "with_test_grants_and_d1": applied,
            "role_attributes": identities, "password_hash_rejected": password_check,
        })
        return owner, identity
    except BaseException:
        await owner.close()
        raise


async def wait_rustfs(s3):
    async with asyncio.timeout(12):
        while True:
            try:
                await asyncio.to_thread(s3.list_buckets)
                return
            except (BotoCoreError, ClientError):
                await asyncio.sleep(0.2)


def read_events(path):
    return [json.loads(line) for line in path.read_text().splitlines()] if path.is_file() else []


async def scenario(stack, case, verify, db, config, env, evidence, processes, system_id, ddl, listeners, runtime, termination):
    from openapi_check import SPEC

    port = config["ports"]["pg"]
    owner, config["database"] = await prepare(verify, db, port, system_id, ddl, runtime / D1, GRANTS, evidence)
    s3 = boto3.client(
        "s3", endpoint_url=env["S3_ENDPOINT_URL"], aws_access_key_id=env["AWS_ACCESS_KEY_ID"],
        aws_secret_access_key=env["AWS_SECRET_ACCESS_KEY"], region_name=env["AWS_DEFAULT_REGION"],
        config=Config(proxies={}, connect_timeout=0.7, read_timeout=2, retries={"total_max_attempts": 1},
                      s3={"addressing_style": "path"}),
    )
    try:
        await wait_rustfs(s3)
        bucket = env["RAW_BUCKET"]
        await asyncio.to_thread(s3.create_bucket, Bucket=bucket)
        if case == "success":
            await asyncio.to_thread(s3.put_bucket_versioning, Bucket=bucket, VersioningConfiguration={"Status": "Enabled"})
        versioning = (await asyncio.to_thread(s3.get_bucket_versioning, Bucket=bucket)).get("Status")
        assert versioning == ("Enabled" if case == "success" else None)
        with socket.socket() as denied:
            denied.bind((HOST, 0))
            config["denied_port"] = denied.getsockname()[1]
            probe = launch(stack, "probe", config, env, evidence, processes, runtime, termination.check)
            assert await asyncio.to_thread(probe.wait, 5) == 0
            assert (evidence / "guard-probe.log").read_text().splitlines() == [
                "socket.connect: destination outside this smoke run",
                "socket.connect: destination outside this smoke run",
                "socket.getaddrinfo: destination outside this smoke run",
            ]

        def start(kind):
            role = "rag_app" if kind == "api" else "rag_pipeline"
            return launch(stack, kind, config, env | {"DATABASE_URL": db.dsn(port, "smoke_v23", role)},
                          evidence, processes, runtime, termination.check, listeners.get(kind))

        async with httpx.AsyncClient(base_url=f"http://{HOST}:{config['ports']['api']}", trust_env=False, timeout=8) as api, \
                   httpx.AsyncClient(base_url=f"http://{HOST}:{config['ports']['pipeline']}", trust_env=False, timeout=8) as pipe:
            api_spec = await ready(api, start("api"))
            pipeline = start("pipeline")
            if case == "startup-failure":
                code = await asyncio.to_thread(pipeline.wait, 15)
                assert code == 3 and "버전 관리가 켜져 있지 않습니다" in (evidence / "pipeline.log").read_text()
                assert (await api.get("/openapi.json")).status_code == 200
                with socket.socket() as check:
                    check.settimeout(0.5)
                    assert check.connect_ex((HOST, config["ports"]["pipeline"])) != 0
                assert not await owner.fetchval("SELECT EXISTS(SELECT 1 FROM pipeline_job)")
                dump(evidence / "startup-failure.json", {
                    "reason": "RustFS bucket versioning disabled", "pipeline_exit": code,
                    "api_was_running": True, "queue_rows": 0,
                })
            else:
                pipe_spec = await ready(pipe, pipeline)
                for name, schema in (("rag_api", api_spec), ("rag_pipeline", pipe_spec)):
                    assert schema["info"]["title"] == name
                    assert all(method.lower() in schema["paths"][path] for method, path in SPEC[name])
                    dump(evidence / f"{name}-openapi.json", schema)
                await flow((api, pipe), (api_spec, pipe_spec), lambda: start("worker"), owner, s3, bucket, evidence, db.FIN)

        activity = {row["pid"]: (row["application_name"], row["usename"]) for row in await owner.fetch("""
            SELECT pid,application_name,usename FROM pg_stat_activity
            WHERE datname=current_database() AND application_name LIKE 'smoke-%'
        """)}
        for kind in ("api", "pipeline") if case == "startup-failure" else ("api", "pipeline", "worker"):
            records = read_events(evidence / f"{kind}-observations.jsonl")
            connections = [r for r in records if "backend" in r and "query" not in r]
            assert {r["connection"] for r in connections} == ({"pool", "queue"} if kind == "worker" else {"pool"})
            assert all(r["process"] == processes[kind].pid for r in records)
            if kind in ("api", "pipeline"):
                assert any(r.get("active_pack") == "it_service" for r in records) == (
                    kind == "api" or case == "success")
            for item in connections:
                backend = item["backend"]
                if kind != "pipeline" or case == "success":
                    assert activity.get(backend) == (f"smoke-{kind}-{item['connection']}", item["login"]), (activity, item)
                else:
                    assert backend not in activity
            if kind == "worker":
                assert any(r.get("query") == "claim" and r["backend"] in
                           {c["backend"] for c in connections if c["connection"] == "queue"} for r in records)
        assert len({process.pid for process in processes.values()}) == len(processes)
        if case == "success":
            assert all(proc.poll() is None for name, proc in processes.items() if name != "probe")
        dump(evidence / "live-postgres-sessions.json", activity)
        dump(evidence / "endpoints.json", {"database": config["database"], "ports": config["ports"], "bucket_versioning": versioning})
    finally:
        s3.close()
        await owner.close()


def one_run(args, case, verify, db, receiver, helpers, runtime, evidence, termination):
    started = datetime.now(KST)
    evidence.mkdir()
    print(f"{case} start {started.isoformat(timespec='seconds')}", flush=True)
    name = f"rag-v23-smoke-{uuid4().hex[:12]}"
    cleanup, processes, ports = {}, {}, {}
    with tempfile.TemporaryDirectory(prefix=f"{name}-") as temporary:
        scratch = Path(temporary)
        clean = verify["clean_environment"](scratch)
        clean.update(RUSTFS_ACCESS_KEY=f"{name}-access", RUSTFS_SECRET_KEY=f"{name}-{uuid4().hex}")
        docker = Docker(args, clean, name, cleanup)
        try:
            with ExitStack() as stack:
                ddl = verify["input_sql"](args.v23_sql, "v23", scratch)
                pg, system_id = stack.enter_context(postgres(args, scratch, clean, termination.check))
                ports["pg"] = pg
                termination.check()
                ports["rustfs"] = docker.start(stack, evidence, termination.check)
                termination.check()
                model, _, events = stack.enter_context(receiver(lambda _: [1.0] + [0.0] * 1023,
                                                               evidence / "network-violations.log"))
                ports["model"] = model
                listeners = {}
                for kind in ("api", "pipeline"):
                    listener = stack.enter_context(socket.socket())
                    listener.bind((HOST, 0))
                    listener.listen()
                    ports[kind] = listener.getsockname()[1]
                    listeners[kind] = listener
                env = clean | {
                    "PYTHONPATH": os.pathsep.join(map(str, (helpers, runtime / "apps"))),
                    "AWS_ACCESS_KEY_ID": clean["RUSTFS_ACCESS_KEY"], "AWS_SECRET_ACCESS_KEY": clean["RUSTFS_SECRET_KEY"],
                    "S3_ENDPOINT_URL": f"http://{HOST}:{ports['rustfs']}", "RAW_BUCKET": name,
                    "EMBED_BASE_URL": f"http://{HOST}:{model}/v1", "LLM_BASE_URL": f"http://{HOST}:{model}/v1",
                    "EMBED_MODEL": "fixture-embedding", "LLM_MODEL": "fixture-llm",
                    "EMBED_TOKENIZER_PATH": str(args.tokenizer), "ACTIVE_PACKS": "base,it_service", "DB_POOL_SIZE": "1",
                }
                for key in ("RUSTFS_ACCESS_KEY", "RUSTFS_SECRET_KEY"):
                    del env[key]
                asyncio.run(termination.run(scenario(stack, case, verify, db, {"ports": ports, "evidence": str(evidence)},
                                                     env, evidence, processes, system_id, ddl, listeners, runtime, termination)))
                assert "llm.warmup" in events
                if case == "success":
                    assert {"embedding.passage", "embedding.query", "llm.answer"} <= set(events)
                dump(evidence / "model-calls.json", events)
        finally:
            for log in ("postgres.log", "postgres-commands.log"):
                if (scratch / log).is_file():
                    shutil.copyfile(scratch / log, evidence / log)
            cleanup["process_exit"] = {kind: proc.poll() for kind, proc in processes.items()}
            cleanup["closed_ports"] = []
            for port in ports.values():
                with socket.socket() as check:
                    check.settimeout(0.5)
                    if check.connect_ex((HOST, port)) != 0:
                        cleanup["closed_ports"].append(port)
            cleanup["postgres_pid_file_absent"] = not (scratch / "pg/postmaster.pid").exists()
            cleanup["termination_signal"] = termination.signum
            dump(evidence / "cleanup.json", cleanup)
            assert cleanup["postgres_pid_file_absent"]
            assert set(cleanup["closed_ports"]) == set(ports.values())
            assert all(code is not None for code in cleanup["process_exit"].values())
            violation = evidence / "network-violations.log"
            assert not violation.exists() or not violation.stat().st_size, f"Unexpected network or mock request: {violation}"
    termination.check()
    ended = datetime.now(KST)
    dump(evidence / "timing.json", {"start_kst": started, "end_kst": ended, "seconds": (ended - started).total_seconds()})
    print(f"{case} passed {ended.isoformat(timespec='seconds')} ({ended - started})", flush=True)


def main(termination):
    if not __debug__:
        raise RuntimeError("Run without Python optimization so smoke assertions are enabled")
    args = cli()
    assert args.docker and args.docker_socket.is_socket(), "Supply an installed Docker CLI and a local Unix socket"
    args.docker_socket = args.docker_socket.resolve()
    args.v23_sql, args.pg_bin, args.tokenizer = (path.resolve(strict=True) for path in (args.v23_sql, args.pg_bin, args.tokenizer))
    if args.pg_library:
        args.pg_library = args.pg_library.resolve(strict=True)
    args.artifacts = args.artifacts.resolve()
    assert sha(args.tokenizer) == TOKENIZER_SHA, "Use the pinned KURE-v3 tokenizer without modifying it"
    args.artifacts.mkdir(mode=0o700)
    os.environ.clear()
    os.environ.update(PATH=os.defpath, AWS_CONFIG_FILE=os.devnull, AWS_SHARED_CREDENTIALS_FILE=os.devnull,
                      AWS_EC2_METADATA_DISABLED="true", AWS_DEFAULT_REGION="us-east-1", TZ="Asia/Seoul")
    with tempfile.TemporaryDirectory(prefix="rag-v23-pinned-fixture-") as temporary:
        runtime = Path(temporary)
        file_count = extract_git(BASE, runtime, "apps", D1, "tests/openapi_check.py")
        helpers, verify = fixtures(runtime)
        dump(args.artifacts / "inputs.json", {
            "execution_sha": git("rev-parse", "HEAD").decode().strip(), "apps_baseline": BASE,
            "fixture_sha": FIXTURE, "pinned_product_files": file_count,
            "v23_sql": str(args.v23_sql), "v23_sha256": sha(args.v23_sql), "d1_path": D1, "d1_sha256": sha(runtime / D1),
            "tokenizer": str(args.tokenizer), "tokenizer_sha256": TOKENIZER_SHA, "pg_bin": str(args.pg_bin), "rustfs_tag": IMAGE,
            "synthetic_source_sha256": hashlib.sha256(SOURCE).hexdigest(),
        })
        import v23_transition_db as db
        from v23_transition_io import receiver

        for case in ("success", "startup-failure") if args.case == "both" else (args.case,):
            termination.check()
            one_run(args, case, verify, db, receiver, helpers, runtime, args.artifacts / case, termination)


if __name__ == "__main__":
    try:
        with termination_signals() as stop:
            main(stop)
    except StopRequested as exc:
        print(f"Smoke interrupted by signal {exc.args[0]}; see cleanup evidence.", file=sys.stderr)
        raise SystemExit(128 + exc.args[0])
