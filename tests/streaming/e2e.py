"""스트리밍을 끝까지 돌려 봄(README.md). 부분: story · rules · outage · nap · lost · leaks · off, 고른 때만 long_snapshot"""
import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path

import asyncpg
import httpx
from fakes import real_tokenizer_path
from stack import CONNECT, SERVICES, STREAM, Stack, new_passwords, quiet, timed, wait
from test_api_documents_admin import ADMIN_UID, DOCS, EMP_UID, _as, _ctx
from test_api_documents_approval_scope import _app
from test_api_rate_limits import FIN, HR, http, isolated_db, role_pool
from test_document_workflow_e2e import DESIGNATED_UID, UPLOAD, _make_pipe_app, _md, _prepare_both
from test_ingest_reservation_recovery import rustfs
from test_pipeline_management import versions
from test_pipeline_worker import CountingEmbedder

from rag_pipeline import worker
from rag_pipeline.storage import OriginalStore, S3Storage
from rag_shared.auth_context import get_auth_context
from rag_shared.embed_tokens import load_tokenizer

MARK = "SECRETMARK"  # 나가면 안 되는 글마다 심음
REASON = "REASONMARK"  # 문서를 관리한 사유: 감사 토픽에만
SHORT = {"ingestion_stuck": {"seconds": {"markdown": 45, "converted": 45, "batch": 45}}, "restore_stuck": {"seconds": 45}}
TABLES = {"document_intake": "intake_id", "pipeline_job_result": "job_id", "document_version": "version_id", "data_sync_log": "sync_id",
          "answer_feedback": "feedback_id", "answer_run": "trace_id", "doc_lineage_event": "event_id"}
ACCESS_SQL = """
SELECT 'slot ' || slot_name FROM pg_replication_slots WHERE database = current_database()
UNION ALL SELECT 'publication ' || pubname FROM pg_publication
UNION ALL SELECT 'table ' || grantee || ' ' || table_name || ' ' || privilege_type FROM information_schema.role_table_grants WHERE grantee IN ('rag_cdc', 'rag_ops_writer')
UNION ALL SELECT 'column ' || grantee || ' ' || table_name || ' ' || column_name FROM information_schema.role_column_grants WHERE grantee IN ('rag_cdc', 'rag_ops_writer')
UNION ALL SELECT 'function ' || r || has_function_privilege(r, 'public.fn_stream_settings()', 'EXECUTE') FROM unnest(ARRAY['rag_cdc', 'rag_ops_writer']) r
UNION ALL SELECT 'schema ' || coalesce(nspacl::text, '') FROM pg_namespace WHERE nspname = 'public'
UNION ALL SELECT 'beats ' || count(*) FROM cdc_heartbeat
ORDER BY 1
"""


class Run:
    def __init__(self, db, stack, pipe, api, work, pipe_pool, app_pool):
        self.db, self.stack, self.pipe, self.api, self.work = db, stack, pipe, api, work
        self.pipe_pool, self.app_pool, self.numbers, self.problems = pipe_pool, app_pool, {}, []

    def check(self, what: str, found, expected) -> None:
        good = found == expected
        print(f"{'  ok ' if good else 'FAIL '} {what}" + ("" if good else f"\n       나온 것 {found}\n       맞는 것 {expected}"), flush=True)
        if not good:
            self.problems.append(what)

    async def soon(self, what: str, look, expected, seconds: float = 90) -> float:
        """`look()` 이 `expected` 가 될 때까지 기다림."""
        began, found = time.monotonic(), None
        while time.monotonic() - began < seconds:
            if (found := await look()) == expected:
                break
            await asyncio.sleep(1)
        self.check(what, found, expected)
        return time.monotonic() - began

    async def index(self, doc_id: str, *columns: str):
        row = await self.db.owner.fetchrow(f"SELECT {', '.join(columns)} FROM doc_lineage_index WHERE doc_id = $1", doc_id)
        return tuple(row) if row else None

    async def upload(self, doc_id: str, actor: str = "fin_mgr", *, mode: str = "new", body: str = "처음", handle: bool = True, **head) -> str:
        data = {"mode": mode, "reason": f"{MARK} 올린 사유"} | ({"doc_id": doc_id} if mode != "new" else {})
        text = _md(doc_id, title=f"{MARK} 제목", body=f"## 제1조\n{MARK} 본문 {body}\n", **{"doc_type": "official_policy"} | head)
        res = await self.pipe.post(UPLOAD, data=data, files={"file": ("doc.md", text.encode(), "text/markdown")}, headers=_as(actor))
        assert res.status_code == 202, res.text
        if handle:
            await self.drain()
        return res.json()["job_id"]

    async def drain(self) -> None:
        async with self.pipe_pool.acquire() as conn:
            while await self.work.run_once(conn):
                pass

    async def manage(self, doc_id: str, action: str, body: dict | None = None, *, handle: bool = True) -> None:
        res = await self.api.post(f"{DOCS}/{doc_id}/{action}", json=(body or {}) | {"reason": f"{REASON} {action}"}, headers=_as("admin"))
        assert res.status_code in (200, 202), res.text
        if handle:
            await self.drain()

    async def audit(self, action: str, detail: dict, *, user=EMP_UID) -> None:
        await self.app_pool.execute("INSERT INTO auth_audit_log (actor_user_id, action, detail_json, ip_address) VALUES ($1, $2, $3, '192.0.2.77')",
                                    user, action, json.dumps(detail))

    async def person(self) -> uuid.UUID:
        user = uuid.uuid4()
        await self.db.owner.execute("INSERT INTO user_account (user_id, login_id, name) VALUES ($1, $2, 'e2e')", user, f"e2e_{user.hex[:12]}")
        return user

    async def incidents(self) -> Counter:
        return Counter(row["rule_name"] for row in await self.db.owner.fetch("SELECT rule_name FROM ops_debug_incident"))

    async def settings(self, **changes) -> None:
        """시험용 설정 함수의 값(DB 의 CHECK 를 지나지 않는 짧은 시한을 쓰려고)."""
        await self.db.owner.execute("DELETE FROM e2e_settings")
        await self.db.owner.executemany("INSERT INTO e2e_settings VALUES ($1, $2)", [(key, json.dumps(value)) for key, value in changes.items()])
        await asyncio.sleep(11)  # 다시 읽는 주기


def trace() -> str:
    return f"req-{uuid.uuid4().hex}"


def rules_with(**changes) -> dict:
    base = json.loads((STREAM / "defaults.json").read_text(encoding="utf-8"))["anomaly_rules"]
    return {rule: ({**value, **changes[rule]} if rule in changes else value) for rule, value in base.items()}


async def seed(db) -> None:
    """켜기 전에 있던 것: 팩으로 들어온 문서, 90일이 지나 결과가 지워진 접수, 지난 감사."""
    await db.owner.execute("INSERT INTO document (doc_id, title, doc_type, dept_owner, security_level, allowed_depts)"
                           " VALUES ('PACK-1', 'pack', 'official_policy', 'FIN', 'C', '{ALL_EMP}')")
    await db.owner.execute("INSERT INTO document_version (doc_id, doc_version, raw_markdown, content_hash, version_status) VALUES ('PACK-1', 'v1.0', $1, 'h', 'active')", MARK)
    old = datetime.now(UTC) - timedelta(days=100)
    for i in range(30):
        await db.owner.execute("INSERT INTO document_intake (kind, via, doc_lineage_key, sync_quarter, source_type, object_uri, object_version_id, file_hash, created_at)"
                               " VALUES ('ingest', 'upload', $1, '2026-Q3', 'official_policy', $2, 'v', 'h', $3)", f"OLD-{i}", f"s3://x/{i}", old)
        await db.owner.execute("INSERT INTO auth_audit_log (actor_user_id, action, detail_json, created_at) VALUES ($1, 'acl_denied', $2, $3)",
                               EMP_UID, json.dumps({"reason": "grade_a_denied", "trace_id": trace(), "doc_id": "OLD-1"}), old)


async def fifty(run: Run, name: str) -> None:
    with timed(f"문서 50개 올리기 초({name})", run.numbers):
        for i in range(50):
            await run.upload(f"IT-{name.upper()}-{i}", "company_admin")


async def story(run: Run) -> None:
    """문서 하나의 일생. 단계마다 색인의 상태가 맞고, 레이크의 이력이 때 순서로 모두 있음."""
    doc, stage = "IT-FIN-501", lambda: run.index("IT-FIN-501", "latest_stage", "latest_outcome")
    await run.upload(doc, "fin_mgr")
    await run.soon("올림 → 검수 대기", stage, ("pending_review", "done"))
    first = (await versions(run.db.owner, doc))["v1.0"]["version_id"]
    await run.manage(doc, f"versions/{first}/approve")
    await run.soon("승인 → 게시", stage, ("published", "done"))
    before = await run.index(doc, "updated_at", "latest_job_id")
    for _ in range(3):
        assert (await run.api.get(f"/api/v1/documents/{doc}", headers=_as("fin_emp"))).status_code == 200
    await run.upload(doc, "fin_mgr", mode="new_version", body="새 금액")
    second = (await versions(run.db.owner, doc))["v1.1"]["version_id"]
    await run.soon("새 판이 검수 대기에 멈춤(지금 판은 앞 판)", lambda: run.index(doc, "latest_stage", "current_version_id"), ("pending_review", first))
    stuck = await run.index(doc, "updated_at", "latest_job_id")
    for _ in range(3):
        assert (await run.api.get(f"/api/v1/documents/{doc}", headers=_as("fin_emp"))).status_code == 200
    await asyncio.sleep(5)
    run.check("누가 열어도 그대로", await run.index(doc, "updated_at", "latest_job_id"), stuck)
    run.check("앞 상태와는 다름", before != stuck, True)
    await run.manage(doc, f"versions/{second}/approve")
    await run.soon("새 판 승인 → 게시", lambda: run.index(doc, "latest_stage", "current_version_id"), ("published", second))
    await run.manage(doc, "rollback", {"current_version_id": str(second)})
    await run.soon("되돌리기 → 앞 판 게시", lambda: run.index(doc, "latest_stage", "current_version_id"), ("published", first))
    await run.manage(doc, "unpublish")
    await run.soon("내림", lambda: run.index(doc, "latest_stage", "current_version_id", "origin_type"), ("retired", None, "upload"))
    await run.soon("팩 문서", lambda: run.index("PACK-1", "latest_stage", "origin_type", "latest_outcome"), ("published", "seed_or_pack", "none"))

    db = {row["at"] for row in await run.db.owner.fetch(
        "SELECT to_char(created_at, 'YYYY-MM-DD HH24:MI:SS') || ' ' || action AS at FROM auth_audit_log"
        " WHERE detail_json ->> 'doc_id' = $1 AND action LIKE 'doc\\_%' AND action NOT IN ('doc_view', 'doc_upload')", doc)}
    await lake_catches_up(run)
    rows = run.stack.history(doc)
    print("\n".join("       " + " | ".join(row) for row in rows))
    run.check("이력이 때 순서", [row[0] for row in rows], sorted(row[0] for row in rows))
    run.check("감사의 일이 모두 있음", {f"{row[0]} {row[1]}" for row in rows if row[1].startswith("doc_")}, db)
    run.check("일의 수", Counter(row[1] for row in rows if not row[1].startswith("doc_")),
              Counter({"received": 2, "finished": 5, "pending_review": 2, "active": 3, "archived": 3}))


async def lake_catches_up(run: Run, seconds: float = 120) -> list[dict]:
    """레이크의 서로 다른 줄 수가 DB 의 줄 수와 같아질 때까지."""
    async def in_db() -> dict:
        return {table: await run.db.owner.fetchval(f"SELECT count(*) FROM {table}") for table in TABLES}
    began = time.monotonic()
    while True:
        rows, expected = await asyncio.to_thread(run.stack.lake), await in_db()
        found = {table: len({row["pk"] for row in rows if row["source_table"] == table}) for table in TABLES}
        if found == expected or time.monotonic() - began > seconds:
            run.check(f"레이크의 줄 = DB 의 줄 {sum(expected.values())}", found, expected)
            return rows
        await asyncio.sleep(5)


async def outage(run: Run) -> None:
    """하나씩 끄고 문서 50개를 넣은 뒤 다시 켬. 커넥터와 Flink 는 갑자기 죽임(두 번 들어오는 것이 생기게)."""
    # 커넥터가 읽은 자리를 적게 함(1분마다 적음): 갑자기 죽이면 앞 부분의 줄이 다시 와, 그때 꺼져 있던 규칙이 지금 설정으로 셈
    await asyncio.to_thread(run.stack.compose, "restart", "connect")
    await asyncio.to_thread(run.stack.connect_up)
    before = await run.incidents()
    for name, services in (("connect", ["connect"]), ("kafka", ["kafka"]), ("flink", ["jobmanager", "taskmanager"])):
        await asyncio.to_thread(run.stack.compose, "kill", *services)
        started_at = await run.db.owner.fetchval("SELECT pg_current_wal_lsn()::text")
        await fifty(run, name)
        if name == "connect":
            run.numbers["문서 하나가 쓴 WAL KB"] = await run.db.owner.fetchval("SELECT round(pg_wal_lsn_diff(pg_current_wal_lsn(), $1::text::pg_lsn) / 50 / 1024)::int", started_at)
        await asyncio.to_thread(run.stack.compose, "up", "-d", *SERVICES)
        with timed(f"{name} 다시 켠 뒤 따라잡은 초", run.numbers):
            rows = await lake_catches_up(run, 240)
        distinct = len({(row["source_table"], row["pk"], row["lsn"]) for row in rows})
        run.numbers[f"{name} 뒤 두 번 들어온 줄"] = len(rows) - distinct
        await run.soon(f"{name}: 50개 모두 게시로 보임", lambda: run.db.owner.fetchval(
            "SELECT count(*) FROM doc_lineage_index WHERE doc_id LIKE $1 AND latest_stage = 'published'", f"IT-{name.upper()}-%"), 50)
    run.check("두 번 들어온 줄도 이력에는 한 번", [row[1] for row in await asyncio.to_thread(run.stack.history, "IT-KAFKA-0")], ["received", "active", "finished"])
    run.check("끄고 켜는 동안 헛알림 없음", await run.incidents(), before)


async def nap(run: Run) -> None:
    """Flink 가 규칙의 시간보다 오래 꺼진 사이의 "찔러 봄". 사이에 다른 감사 줄이 많이 낌."""
    await run.settings(anomaly_rules=rules_with(grade_a_probe={"minutes": 1}))
    before = await run.incidents()
    await asyncio.to_thread(run.stack.compose, "stop", "jobmanager", "taskmanager")
    for between in (0, 300, 3000):
        person = await run.person()
        for _ in range(5):
            await run.audit("acl_denied", {"doc_id": "D-1", "reason": "grade_a_denied", "trace_id": trace()}, user=person)
            await many_views(run, between)
    await asyncio.sleep(66)
    await asyncio.to_thread(run.stack.compose, "up", "-d", *SERVICES)
    await run.soon("꺼진 사이의 찔러 봄 셋을 모두 찾음", run.incidents, before + Counter(grade_a_probe=3), 120)
    await run.settings()


async def many_views(run: Run, times: int) -> None:
    await run.db.owner.execute("INSERT INTO auth_audit_log (actor_user_id, action, detail_json) SELECT $1, 'doc_view',"
                               " jsonb_build_object('doc_id', 'D-1', 'via', 'current', 'trace_id', 'req-many', 'security_level', 'C', 'other_dept', false) FROM generate_series(1, $2)", EMP_UID, times)


async def long_snapshot(run: Run) -> None:
    """감사가 많은 회사에서 슬롯을 되살림: 감사의 스냅샷을 읽는 데 30초가 넘고 작업 결과는 그 뒤에 옴. 디스크 4GB, 고른 때만 돎."""
    await lost(run, 1_500_000)


async def lost(run: Run, views: int = 0) -> None:
    """슬롯이 버려진 사이에 온 결과: 되살린 뒤 끝난 접수를 멈췄다고 하지 않음. 이력도 DB 와 다시 같아짐."""
    owner, ended, down = run.db.owner, f"IT-LOST-{views}-1", f"IT-LOST-{views}-2"  # 끊긴 사이에 끝난 것 · 내린 것
    await run.settings(anomaly_rules=rules_with(**SHORT))
    before = await run.incidents()
    await run.upload(down, "company_admin")
    await run.upload(ended, "company_admin", handle=False)
    await asyncio.sleep(5)
    await asyncio.to_thread(run.stack.compose, "stop", "connect")
    await run.drain()
    await run.manage(down, "unpublish")
    await many_views(run, views)
    limit = await owner.fetchval("SHOW max_slot_wal_keep_size")
    try:
        await owner.execute("ALTER SYSTEM SET max_slot_wal_keep_size = '64MB'")
        await owner.execute("SELECT pg_reload_conf()")
        for _ in range(2):
            await owner.execute("SELECT count(pg_logical_emit_message(false, 'e2e', repeat(md5(i::text), 32768))) FROM generate_series(1, 100) i")
            await owner.execute("SELECT pg_switch_wal()")
            await owner.execute("CHECKPOINT")
        status = "SELECT wal_status FROM pg_replication_slots WHERE slot_name = 'rag_cdc'"
        run.check("슬롯이 버려짐", await owner.fetchval(status), "lost")
        await asyncio.to_thread(run.stack.compose, "up", "-d", "connect")
        await asyncio.to_thread(run.stack.connect_up)
        with timed("슬롯 되살리기 초", run.numbers):
            admin = run.db.root._replace(path=f"/{run.db.name}").geturl()
            script, env = str(STREAM / "recover-slot.sh"), os.environ | {"CONNECT_URL": CONNECT, "ADMIN_DATABASE_URL": admin}
            await asyncio.to_thread(quiet, script, env=env)
        await run.soon("슬롯이 다시 살아남", lambda: owner.fetchval(status), "reserved")
        refused = await asyncio.to_thread(subprocess.run, [script], env=env, capture_output=True, text=True)
        run.check("살아 있는 슬롯은 any 없이 지우지 않음", (refused.returncode, await owner.fetchval(status)), (1, "reserved"))
        with tempfile.TemporaryDirectory() as folder:  # 슬롯을 지우는 데서 실패함
            fake = Path(folder, "psql")
            fake.write_text(f'#!/bin/bash\n[[ "$*" == *pg_drop* ]] && exit 1\nexec {shutil.which("psql")} "$@"\n')
            fake.chmod(0o755)
            broken = await asyncio.to_thread(subprocess.run, [script, "any"], env=env | {"PATH": f"{folder}:{env['PATH']}"}, capture_output=True)
        state = httpx.get(f"{CONNECT}/connectors/rag-cdc/status", timeout=10).json()["connector"]["state"]
        run.check("되살리다 멈추면 커넥터가 멈춰 있음", (broken.returncode != 0, state), (True, "STOPPED"))
        await asyncio.to_thread(quiet, script, "any", env=env)
        await run.soon("any 로 다시 돌리면 살아남", lambda: owner.fetchval(status), "reserved")
    finally:
        await owner.execute(f"ALTER SYSTEM SET max_slot_wal_keep_size = '{limit}'")
        await owner.execute("SELECT pg_reload_conf()")
    await lake_catches_up(run, 400)
    await run.soon("끊긴 사이에 끝난 문서가 게시로 보임", lambda: run.index(ended, "latest_stage"), ("published",), 300)
    await run.soon("끊긴 사이에 내린 문서", lambda: run.index(down, "latest_stage"), ("retired",), 300)

    async def histories() -> dict:
        return {doc: [row[1] for row in await asyncio.to_thread(run.stack.history, doc)] for doc in (down, "IT-ON-0")}
    await run.soon("스냅샷을 다시 읽어도 이력은 한 번씩, 끊긴 사이의 일은 뒤에", histories, {
        down: ["received", "active", "finished", "doc_unpublish", "archived"], "IT-ON-0": ["received", "active", "finished"]}, 300)
    await asyncio.sleep(60)  # 시한 45초 + 기다림 30초
    run.check("끊긴 사이에 끝난 접수로 울리지 않음", await run.incidents(), before)
    await run.settings()


async def rules(run: Run) -> None:
    """규칙 여섯: 평소 일로는 울리지 않고, 울려야 할 때 울림."""
    await run.settings(anomaly_rules=rules_with(**SHORT))
    # 작업의 연결은 첫 줄이 와야 열림. 평소 일: 답변 여섯 번(같은 문서 다섯), A급 다섯을 인용한 신고 하나를 엶, 원문 29건
    usual, docs = await run.person(), [f"D-{i}" for i in range(35)]
    levels = rules_with()["mass_answer_view"]["levels"]

    async def answer(user, chosen, **changes):
        await run.audit("qa_answer", {"trace_id": trace(), "answered_at": "2026-12-27T09:00:00.000+09:00", "result": "answered", "llm": "local", "docs": [
            {"doc_id": d, "version_id": str(uuid.uuid4()), "security_level": levels[0], "shown": True, "sent": True} | changes for d in chosen]}, user=user)

    async def view(user, chosen, **facts):
        for d in chosen:
            await run.audit("doc_view", {"doc_id": d, "via": "current", "trace_id": trace()} | facts, user=user)

    async def denied(user, traces, reason="grade_a_denied"):
        for t in traces:
            await run.audit("acl_denied", {"doc_id": "D-1", "reason": reason, "via": "feedback", "trace_id": t}, user=user)

    async def report(kind, times):
        for _ in range(times):
            await run.db.owner.execute("INSERT INTO answer_feedback (user_id, dept_code, knowledge_pack, query_text, answer_snapshot, comment, feedback_type, resolution_note)"
                                       " VALUES ($1, 'FIN', 'common', $2, $2, $2, $3, $2)", usual, MARK, kind)

    for _ in range(6):
        await answer(usual, docs[:5])
    await answer(usual, docs[:35], shown=False)
    await answer(usual, docs[:35], security_level="C")
    await denied(usual, [trace()] * 5)
    await denied(await run.person(), [trace() for _ in range(9)], "dept_forbidden")
    await view(usual, docs[:29], security_level=levels[1])
    await view(usual, docs, security_level="C", other_dept=False)
    await view(usual, docs, security_level="C")  # 옛 감사 줄: 칸이 없음
    await report("like", 20)
    await report("error_report", 9)
    job = await run.upload("IT-RULE-1", "company_admin")
    print("       처리한 접수", job[:8])
    await asyncio.sleep(15)
    run.check("평소 일로는 울리지 않음", dict(await run.incidents()), {})

    await answer(await run.person(), docs[:30])
    await denied(await run.person(), [trace() for _ in range(5)])
    await view(await run.person(), docs[:15], security_level=levels[1])
    foreign = await run.person()
    await view(foreign, docs[:15], security_level="C", other_dept=True)
    await view(foreign, docs[15:30], security_level=levels[1], other_dept=False)
    await report("error_report", 1)
    burst = {"mass_answer_view": 1, "grade_a_probe": 1, "mass_document_view": 1, "feedback_spike": 1}
    took = await run.soon("횟수 규칙 넷이 한 번씩", lambda: _dict(run.incidents()), burst, 30)
    run.numbers["횟수 규칙이 알리기까지 초"] = round(took, 1)

    await run.upload("IT-STUCK-2", "fin_mgr")  # 검수 대기까지 처리한 뒤 워커를 멈춘 것으로 침
    pending = (await versions(run.db.owner, "IT-STUCK-2"))["v1.0"]["version_id"]
    await run.upload("IT-STUCK-1", "company_admin", handle=False)
    await run.manage("IT-STUCK-2", f"versions/{pending}/approve", handle=False)
    took = await run.soon("멈춘 접수와 멈춘 승인", lambda: _dict(run.incidents()), burst | {"ingestion_stuck": 1, "restore_stuck": 1}, 150)
    run.numbers["멈춘 접수를 알리기까지 초(시한 45)"] = round(took, 1)
    row = await run.db.owner.fetchrow("SELECT doc_id, trace_id, detail_json::text AS detail FROM ops_debug_incident WHERE rule_name = 'ingestion_stuck'")
    run.check("사건의 문서", row and row["doc_id"], "IT-STUCK-1")
    await run.drain()

    await run.settings(anomaly_rules=rules_with(), answer_record={"mode": "off", "pending_hours": 24, "keep_days": 90})
    await answer(await run.person(), docs[:35])
    await asyncio.sleep(8)
    run.check("답변을 남기지 않는 회사에서는 답변 규칙이 멈춤", (await run.incidents())["mass_answer_view"], 1)
    everything = await run.db.owner.fetchval("SELECT string_agg(i::text, ' ') FROM ops_debug_incident i")
    run.check("사건에 사람 · 접속 주소 없음", [word for word in await people(run) if word in everything], [])
    await run.settings()


async def _dict(counter) -> dict:
    return dict(await counter)


async def people(run: Run) -> list[str]:
    return [str(row["user_id"]) for row in await run.db.owner.fetch("SELECT user_id FROM user_account")] + ["192.0.2.77"]


async def leaks(run: Run) -> None:
    """심은 글과 사람. 문서를 관리한 사유는 감사 토픽에만."""
    await run.db.owner.execute("INSERT INTO data_sync_log (sync_kind, source_key, changed_count, status, raw_uri, executed_by) VALUES ('law_sync', 'k', 1, 'installed', $1, $2)", MARK, FIN)
    await run.db.owner.execute("INSERT INTO pipeline_job_result (job_id, job_type, doc_lineage_key, outcome, error_message) VALUES ($1, 'ingest', 'IT-LEAK', 'failed', $2)", uuid.uuid4(), MARK)
    await run.audit("dict_update", {"before": MARK, "trace_id": trace()})
    await run.audit("policy_update", {"value": MARK, "trace_id": trace()})
    await run.db.owner.execute("INSERT INTO answer_run VALUES ($1, now(), $2)", trace(), json.dumps(
        {"attempts": [], "evidence": ["IT-1::v1.0::c001"], "rewrite": "none", "sentences": None, "llm_error": None, "ms": {"total": 1},
         "versions": {"code": None, "prompt": None, "dictionary": None, "embedding": None, "data": None, "policy": {}}}))
    # 읽지 못하는 메시지: 원본은 어디에도 옮겨지지 않음
    await asyncio.to_thread(subprocess.run, ["docker", "exec", "-i", "rag-stream-e2e-kafka-1", "env", "KAFKA_HEAP_OPTS=-Xmx128m", "/opt/kafka/bin/kafka-console-producer.sh",
                                             "--bootstrap-server", "kafka:9092", "--topic", "rag.cdc.intake.v1"], input=f"{MARK}BROKEN\n", text=True, check=True, capture_output=True)
    rows = await lake_catches_up(run)
    lines = await asyncio.to_thread(run.stack.messages)
    audit = [line for line in lines if '"table":"auth_audit_log"' in line]
    rest = [line for line in lines if '"table":"auth_audit_log"' not in line]
    run.numbers["본 줄(토픽 · 레이크)"] = (len(lines), len(rows))
    lake, two = [json.dumps(row, ensure_ascii=False) for row in rows], [str(tuple(row)) for table in ("doc_lineage_index", "ops_debug_incident")
                                                                       for row in await run.db.owner.fetch(f"SELECT * FROM {table}")]
    run.check("심은 글: 감사 토픽 · 다른 토픽(깨진 줄 하나) · 레이크 · 두 표", [sum(MARK in line for line in place) for place in (audit, rest, lake, two)], [0, 1, 0, 0])
    run.check("관리 사유: 감사 토픽에만", [sum(REASON in line for line in place) > 0 for place in (audit, rest, lake, two)], [True, False, False, False])
    names = await people(run)
    run.check("사람: 감사 토픽에만", [sum(any(name in line for name in names) for line in place) > 0 for place in (audit, rest, lake, two)], [True, False, False, False])
    dead = [json.loads(line) for line in lines if '"source_topic"' in line]
    run.check("읽지 못한 줄은 위치와 코드만", [(d["source_topic"], d["code"], sorted(d)) for d in dead],
              [("rag.cdc.intake.v1", "NOT_A_CHANGE", ["code", "source_offset", "source_partition", "source_topic"])])
    logs = await asyncio.to_thread(run.stack.compose, "logs")
    run.check("비밀번호의 앞뒤가 로그에 없음", [role for role, word in run.stack.passwords.items() if word[:12] in logs or word[-12:] in logs], [])
    run.check("작업 둘이 그대로 돎", await asyncio.to_thread(run.stack.jobs_running), True)


async def off(run: Run, access: list[str]) -> None:
    sql = (STREAM / "deactivate.sql").read_text(encoding="utf-8")
    try:
        await _execute(run.db, sql)
        run.check("커넥터가 도는 동안에는 끄지 않음", True, False)
    except asyncpg.PostgresError as e:
        run.check("커넥터가 도는 동안에는 끄지 않음", "Stop the connector" in str(e), True)
    await asyncio.to_thread(run.stack.compose, "stop", "connect")
    await asyncio.sleep(2)
    await _execute(run.db, sql)
    run.check("슬롯 · 발행 · 권한이 켜기 전과 같음", [row[0] for row in await run.db.owner.fetch(ACCESS_SQL)], access)
    await fifty(run, "OFF")


async def _execute(db, sql: str) -> None:
    """psql 처럼 문장마다 따로: BEGIN … COMMIT 은 파일에 적힌 대로."""
    conn = await asyncpg.connect(db.root._replace(path=f"/{db.name}").geturl())
    try:
        head, _, tail = sql.partition("SELECT pg_drop_replication_slot")
        if not tail:
            await conn.execute(sql)
            return
        drop, _, rest = tail.partition(";")
        for part in (head, "SELECT pg_drop_replication_slot" + drop, rest):
            await conn.execute(part)
    finally:
        await conn.close()


async def go(parts: list[str], s3, raw: str) -> int:
    lake, passwords = None if os.environ.get("E2E_LAKE") == "folder" else f"lineage-{uuid.uuid4().hex}", new_passwords()
    if lake:
        s3.create_bucket(Bucket=lake)
    async with isolated_db() as db, role_pool(db, "rag_pipeline", max_size=3) as pipe_pool, role_pool(db, "rag_app") as app_pool:
        await _prepare_both(db.owner)
        for role, option in (("rag_cdc", "REPLICATION"), ("rag_ops_writer", "")):
            await db.owner.execute(f"DROP ROLE IF EXISTS {role}")
            quoted = await db.owner.fetchval("SELECT quote_literal($1)", passwords[role])
            await db.owner.execute(f"CREATE ROLE {role} LOGIN {option} PASSWORD {quoted}")
        await db.owner.execute("CREATE TABLE e2e_settings (setting_key text PRIMARY KEY, setting_value jsonb NOT NULL); GRANT SELECT ON e2e_settings TO PUBLIC;"
                               "CREATE OR REPLACE FUNCTION public.fn_stream_settings() RETURNS TABLE (setting_key TEXT, setting_value JSONB) LANGUAGE sql STABLE SECURITY DEFINER"
                               " AS 'SELECT s.setting_key, s.setting_value FROM public.e2e_settings s'")
        contexts = {"admin": _ctx(ADMIN_UID, "ADMIN", "COMMON"), "company_admin": _ctx(DESIGNATED_UID, "COMPANY_ADMIN", "COMMON"),  # 뒤의 사람이 올리면 바로 게시
                    "fin_mgr": _ctx(FIN, "DEPT_MANAGER", "FIN"), "hr_mgr": _ctx(HR, "DEPT_MANAGER", "HR"),
                    "fin_emp": _ctx(EMP_UID, "EMPLOYEE", "FIN")}
        pipe_app, api_app = _make_pipe_app(pipe_pool, s3, raw, contexts), _app(app_pool)
        api_app.dependency_overrides[get_auth_context] = pipe_app.dependency_overrides[get_auth_context]
        work = worker.Worker(pipe_pool, OriginalStore(S3Storage(s3, raw)), CountingEmbedder(), load_tokenizer(real_tokenizer_path()))
        stack = Stack(db.name, db.root.port, lake, passwords)
        async with http(pipe_app) as pipe, http(api_app) as api:
            run = Run(db, stack, pipe, api, work, pipe_pool, app_pool)
            await seed(db)
            await fifty(run, "BEFORE")
            access = [row[0] for row in await db.owner.fetch(ACCESS_SQL)]
            try:
                await _execute(db, (STREAM / "activate.sql").read_text(encoding="utf-8"))
                await db.owner.execute("ALTER ROLE rag_ops_writer NOLOGIN")  # DB 가 늦게 뜬 날
                await asyncio.to_thread(stack.up)
                await asyncio.to_thread(stack.connector_on)
                await asyncio.to_thread(wait, "올리기가 한 번 실패", lambda: "30초 뒤에 다시" in stack.compose("logs", "jobmanager"), seconds=120)
                await db.owner.execute("ALTER ROLE rag_ops_writer LOGIN")
                with timed("DB 가 뜬 뒤 작업 둘이 돌기까지 초", run.numbers):
                    await asyncio.to_thread(wait, "작업 둘", stack.jobs_running, seconds=150, every=3)
                await run.soon("켜기 전의 문서가 모두 색인에 있음", lambda: db.owner.fetchval("SELECT count(*) FROM doc_lineage_index"), 50 + 1 + 30)
                run.check("지난 접수와 지난 감사로는 울리지 않음", dict(await run.incidents()), {})
                await fifty(run, "ON")
                for name, part in (("story", story), ("rules", rules), ("outage", outage), ("nap", nap), ("lost", lost), ("long_snapshot", long_snapshot), ("leaks", leaks)):
                    if name in parts:
                        print(f"== {name}", flush=True)
                        await part(run)
                run.check("메모리가 모자라 죽은 것 없음", await asyncio.to_thread(stack.out_of_memory), dict.fromkeys(SERVICES, 0))
                if "off" in parts:
                    print("== off", flush=True)
                    await off(run, access)
            finally:
                if run.problems or sys.exc_info()[0]:
                    logs = stack.compose("logs", "--no-log-prefix", "jobmanager", "taskmanager", "connect").splitlines()
                    print("\n".join([line[:300] for line in logs if re.search(r"ERROR|Error:|Exception:|WARN .*rag_stream", line)][-40:]))
                run.numbers["가장 많이 쓴 메모리 MiB"] = dict(stack.most)
                if path := os.environ.get("E2E_LOGS"):
                    Path(path).write_text(stack.compose("logs", "-t"), encoding="utf-8")
                stack.down()
                await db.owner.execute("SELECT pg_drop_replication_slot(slot_name) FROM pg_replication_slots WHERE slot_name = 'rag_cdc' AND database = current_database()")
                print(json.dumps(run.numbers, ensure_ascii=False, indent=1))
    return len(run.problems)


if __name__ == "__main__":
    chosen = sys.argv[1:] or ["story", "rules", "outage", "nap", "lost", "leaks", "off"]
    with rustfs() as fixture:
        failed = asyncio.run(go(chosen, *fixture))
    print("문제", failed)
    sys.exit(1 if failed else 0)
