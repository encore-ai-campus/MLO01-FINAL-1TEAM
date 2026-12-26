"""Apache AGE 도입부(설정·기동 검증·AgeGraphStore·FallbackGraphStore·AgeGraphSync·age_maintenance) 단위 시험."""
import asyncio
from contextlib import asynccontextmanager
from datetime import date, datetime
import json
import logging
import uuid

import asyncpg
import pytest

from readers import default_reader
from rag_api import main as api_main
from rag_api.auth.context import AuthContext
from rag_api.knowledge_engine.acl import access_filter
from rag_api.knowledge_engine.age_backend import AgeGraphStore, FallbackGraphStore, verify_age_ready
from rag_api.knowledge_engine.pg_backend import PgGraphStore, build_search
from rag_api.knowledge_engine.ports import GraphEdge, IndexUnavailable
from rag_api.shared.config import Config as ApiConfig
from rag_pipeline.age_maintenance import ACTIVE_ASSERTIONS_SQL, parse_args, prune_age_graph, rebuild_age_graph
from rag_pipeline.age_sync import AgeGraphSync
from rag_pipeline.config import Config as PipeConfig
from rag_pipeline.graph_sync import SyncedEdge
from rag_shared.age import agtype_to_str, agtype_to_uuid, merge_edge_cypher_sql
from rag_shared.policy.protection import Gate
from test_app import startup_runner

NOW = datetime(2026, 12, 10, 9, 0)
TODAY = date(2026, 12, 10)
HR = AuthContext(principal_type="user", status="ACTIVE", dept_code="HR", role="EMPLOYEE", active_pack="it_service",
                 snapshot_at=NOW)


def test_graph_config_validation_for_api_and_pipeline():
    cfg = ApiConfig(database_url="x")
    assert (cfg.graph_backend, cfg.age_graph_name, cfg.graph_path_acl_enabled) == ("pg", "rag_graph", True)
    assert (cfg.graph_max_hops, cfg.graph_max_visited, cfg.graph_max_edges,
            cfg.graph_frontier_limit, cfg.graph_timeout_ms) == (5, 64, 256, 32, 2000)
    assert ApiConfig(database_url="x", graph_backend="age", age_graph_name="rag_graph_2").graph_backend == "age"

    for bad_backend in ("neo4j", "", "PG"):
        with pytest.raises(ValueError, match="GRAPH_BACKEND"):
            ApiConfig(database_url="x", graph_backend=bad_backend)
        with pytest.raises(ValueError, match="GRAPH_BACKEND"):
            PipeConfig(database_url="x", raw_bucket="b", graph_backend=bad_backend)

    for bad_name in ("", "RagGraph", "1graph", "rag-graph", "rag_graph;DROP", "a" * 64):
        with pytest.raises(ValueError, match="AGE_GRAPH_NAME"):
            ApiConfig(database_url="x", age_graph_name=bad_name)
        with pytest.raises(ValueError, match="AGE_GRAPH_NAME"):
            PipeConfig(database_url="x", raw_bucket="b", age_graph_name=bad_name)

    for field_name in ("graph_max_hops", "graph_max_visited", "graph_max_edges", "graph_frontier_limit", "graph_timeout_ms"):
        for bad_val in (0, -1, True, False):
            with pytest.raises(ValueError, match=field_name.upper()):
                ApiConfig(database_url="x", **{field_name: bad_val})


def test_agtype_parsers():
    uid = uuid.uuid4()
    assert agtype_to_str(f'"{uid}"') == str(uid)
    assert agtype_to_str("null") is None
    assert agtype_to_str(None) is None
    assert agtype_to_uuid(f'"{uid}"') == uid
    assert agtype_to_uuid("null") is None
    assert agtype_to_uuid("not-a-uuid") is None


def test_verify_age_ready_fails_closed_and_never_runs_load_age():
    class FakeConn:
        def __init__(self, *, has_ext=True, has_graph=True, cypher_err=None):
            self.has_ext, self.has_graph, self.cypher_err = has_ext, has_graph, cypher_err
            self.executed: list[str] = []
            self.fetched: list[str] = []

        @asynccontextmanager
        async def transaction(self):
            yield

        async def fetchval(self, sql, *args):
            self.fetched.append(sql)
            if "pg_extension" in sql:
                return self.has_ext
            if "ag_catalog.ag_graph" in sql:
                return self.has_graph
            return False

        async def execute(self, sql, *args):
            self.executed.append(sql)

        async def fetch(self, sql, *args):
            self.fetched.append(sql)
            if self.cypher_err is not None:
                raise self.cypher_err
            return []

    with pytest.raises(RuntimeError, match="age"):
        asyncio.run(verify_age_ready(FakeConn(has_ext=False), "rag_graph"))
    with pytest.raises(RuntimeError, match="rag_graph"):
        asyncio.run(verify_age_ready(FakeConn(has_graph=False), "rag_graph"))
    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        asyncio.run(verify_age_ready(FakeConn(cypher_err=asyncpg.InsufficientPrivilegeError("denied")), "rag_graph"))

    ok = FakeConn()
    asyncio.run(verify_age_ready(ok, "rag_graph"))
    assert ok.executed == ['SET LOCAL search_path = ag_catalog, "$user", public']
    assert all("LOAD 'age'" not in s for s in (*ok.executed, *ok.fetched))
    assert any("ag_catalog.cypher('rag_graph'" in s and "LIMIT 0" in s for s in ok.fetched)


def test_api_startup_fails_closed_when_graph_backend_age_not_ready(monkeypatch):
    async def fail_ready(conn, graph_name):
        raise RuntimeError(f"AGE not ready: {graph_name}")

    monkeypatch.setattr(api_main, "verify_age_ready", fail_ready)
    run = startup_runner(monkeypatch, api_main.create_app)
    with pytest.raises(RuntimeError, match="AGE not ready: rag_graph"):
        run(GRAPH_BACKEND="age")


def test_age_graph_store_cypher_params_timeout_and_parsing():
    aid, ev = uuid.uuid4(), uuid.uuid4()
    seen_exec: list[str] = []
    seen_fetch: list[tuple[str, tuple]] = []

    class FakeConn:
        def is_in_transaction(self):
            return False

        @asynccontextmanager
        async def transaction(self, *, readonly=False):
            assert readonly is True
            yield

        async def execute(self, sql, *args):
            seen_exec.append(sql)

        async def fetch(self, sql, *args):
            seen_fetch.append((sql, args))
            return [
                {
                    "assertion_id": f'"{aid}"',
                    "subject_key": '"IT-FIN-001"',
                    "object_key": '"IT-FIN-002"',
                    "source_doc_id": '"IT-FIN-001"',
                    "evidence_version_id": f'"{ev}"',
                },
                {
                    "assertion_id": f'"{aid}"',
                    "subject_key": '"IT-FIN-001"',
                    "object_key": '"IT-FIN-003"',
                    "source_doc_id": '"IT-FIN-001"',
                    "evidence_version_id": "null",
                },
            ]

    class FakePool:
        @asynccontextmanager
        async def acquire(self):
            yield FakeConn()

    store = AgeGraphStore(FakePool(), "rag_graph", timeout_ms=1500)
    flt = access_filter(default_reader(HR), ["base", "it_service"], TODAY, gate=Gate.READ)
    out = asyncio.run(store.step_edges(flt, ["IT-FIN-001"], relation_type="precedes", direction="out", limit=10))
    assert seen_exec == ['SET LOCAL search_path = ag_catalog, "$user", public', "SET LOCAL statement_timeout = 1500"]
    assert all("LOAD 'age'" not in s for s in seen_exec)
    sql, args = seen_fetch[0]
    assert "MATCH (s:Doc)-[r:PRECEDES]->(o:Doc) WHERE s.doc_id IN $frontier" in sql
    assert json.loads(args[0]) == {"frontier": ["IT-FIN-001"], "limit": 10}
    assert out == [
        GraphEdge("precedes", "IT-FIN-001", "IT-FIN-002", None, "IT-FIN-001", ev, aid),
        GraphEdge("precedes", "IT-FIN-001", "IT-FIN-003", None, "IT-FIN-001", None, aid),
    ]

    seen_fetch.clear()
    asyncio.run(store.step_edges(flt, ["IT-FIN-002"], relation_type="conflictsWith", direction="in", limit=5))
    assert "MATCH (s:Doc)-[r:CONFLICTS_WITH]->(o:Doc) WHERE o.doc_id IN $frontier" in seen_fetch[0][0]


def test_fallback_graph_store_and_build_search(caplog):
    flt = access_filter(default_reader(HR), ["base", "it_service"], TODAY, gate=Gate.READ)
    expected = [GraphEdge("precedes", "A", "B", None, "A", None, uuid.uuid4())]

    class GoodFallback:
        def __init__(self):
            self.calls = 0

        async def step_edges(self, *args, **kwargs):
            self.calls += 1
            return expected

    class FailingPrimary:
        def __init__(self, exc):
            self.exc = exc

        async def step_edges(self, *args, **kwargs):
            raise self.exc

    for recoverable in (IndexUnavailable("age down"), asyncpg.UndefinedFunctionError("no cypher"),
                        asyncpg.QueryCanceledError("timeout")):
        fb = GoodFallback()
        noted = []
        store = FallbackGraphStore(FailingPrimary(recoverable), fb, on_fallback=noted.append)
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="rag_api.knowledge_engine.age_backend"):
            got = asyncio.run(store.step_edges(flt, ["A"], relation_type="precedes", direction="out", limit=10))
        assert got == expected and fb.calls == 1 and len(noted) == 1
        assert any(getattr(r, "event", None) == "search.graph_fallback" for r in caplog.records)

    for fatal in (OSError("net down"), asyncpg.PostgresConnectionError("conn lost"),
                  asyncpg.CannotConnectNowError("starting"), asyncpg.TooManyConnectionsError("full")):
        fb = GoodFallback()
        store = FallbackGraphStore(FailingPrimary(fatal), fb)
        with pytest.raises(type(fatal)):
            asyncio.run(store.step_edges(flt, ["A"], relation_type="precedes", direction="out", limit=10))
        assert fb.calls == 0

    pg_bundle = build_search(object(), object(), ApiConfig(database_url="x", graph_backend="pg"))
    age_bundle = build_search(object(), object(), ApiConfig(database_url="x", graph_backend="age"))
    assert isinstance(pg_bundle.graph, PgGraphStore)
    assert isinstance(age_bundle.graph, FallbackGraphStore)
    assert isinstance(age_bundle.graph.primary, AgeGraphStore)
    assert isinstance(age_bundle.graph.fallback, PgGraphStore)


def test_age_graph_sync_grade_a_zero_edge_prune_merge_and_rollback():
    vid = uuid.uuid4()
    aid = uuid.uuid4()

    class StubPgSync:
        def __init__(self, result):
            self.result = result

        async def sync_rule_edges(self, conn, head, v, doc):
            return list(self.result)

    class FakeConn:
        def __init__(self, fail_on_merge=False):
            self.calls: list[tuple[str, tuple]] = []
            self.fail_on_merge = fail_on_merge

        async def execute(self, sql, *args):
            self.calls.append((sql, args))
            if self.fail_on_merge and "MERGE" in sql:
                raise asyncpg.UndefinedFunctionError("age broken")

    # 1. A급 승격: synced == [] 이어도 source_doc_id 전체 삭제 수행
    conn_a = FakeConn()
    out_a = asyncio.run(AgeGraphSync(StubPgSync([]), "rag_graph").sync_rule_edges(
        conn_a, {"doc_id": "IT-HR-001"}, vid, {"security_level": "A", "allowed_depts": ["HR"]},
    ))
    assert out_a == []
    assert conn_a.calls[0][0] == 'SET LOCAL search_path = ag_catalog, "$user", public'
    assert "WHERE r.source_doc_id = $doc_id DELETE r" in conn_a.calls[1][0]
    assert json.loads(conn_a.calls[1][1][0]) == {"doc_id": "IT-HR-001"}
    assert len(conn_a.calls) == 2

    # 2. B/C/D 0건 개정: 이전 비-NULL 규칙 간선만 삭제(NULL 수동 명제 보존)
    conn_zero = FakeConn()
    out_zero = asyncio.run(AgeGraphSync(StubPgSync([]), "rag_graph").sync_rule_edges(
        conn_zero, {"doc_id": "IT-FIN-001"}, vid, {"security_level": "C", "allowed_depts": ["ALL_EMP"]},
    ))
    assert out_zero == []
    assert "r.evidence_version_id IS NOT NULL" in conn_zero.calls[1][0]
    assert "r.evidence_version_id <> $vid" in conn_zero.calls[1][0]
    assert json.loads(conn_zero.calls[1][1][0]) == {"doc_id": "IT-FIN-001", "vid": str(vid)}
    assert len(conn_zero.calls) == 2

    # 3. B/C/D 신규 엣지: 정리 후 정렬된 정점 자문 잠금(동시 MERGE 중복 정점 방지) → MERGE 투영
    edge = SyncedEdge(aid, "precedes", "IT-FIN-001", "IT-FIN-002", "IT-FIN-001", vid)
    conn_ok = FakeConn()
    out_ok = asyncio.run(AgeGraphSync(StubPgSync([edge]), "rag_graph").sync_rule_edges(
        conn_ok, {"doc_id": "IT-FIN-001"}, vid, {"security_level": "C", "allowed_depts": ["ALL_EMP"]},
    ))
    assert out_ok == [edge]
    lock_args = [args[0] for sql, args in conn_ok.calls if "pg_advisory_xact_lock" in sql]
    assert lock_args == ["rag_graph:Doc:IT-FIN-001", "rag_graph:Doc:IT-FIN-002"]
    merge_calls = [(sql, args) for sql, args in conn_ok.calls if "MERGE" in sql]
    assert len(merge_calls) == 1
    assert "MERGE (s)-[r:PRECEDES {assertion_id: $assertion_id}]->(o)" in merge_calls[0][0]
    assert json.loads(merge_calls[0][1][0])["assertion_id"] == str(aid)
    assert all("LOAD 'age'" not in sql for sql, _ in conn_ok.calls)

    # 4. AGE 실패 시 예외 전파(호출자 단일 PG 트랜잭션 롤백 유도)
    with pytest.raises(asyncpg.UndefinedFunctionError):
        asyncio.run(AgeGraphSync(StubPgSync([edge]), "rag_graph").sync_rule_edges(
            FakeConn(fail_on_merge=True), {"doc_id": "IT-FIN-001"}, vid, {"security_level": "C", "allowed_depts": ["ALL_EMP"]},
        ))


def test_age_maintenance_rebuild_and_prune_dry_run_and_idempotency():
    active_1, active_2, stale_1 = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    ev = uuid.uuid4()
    args = parse_args(["prune", "--dry-run", "--graph-name", "rag_graph"])
    assert (args.action, args.dry_run, args.graph_name) == ("prune", True, "rag_graph")

    class FakeMaintenanceConn:
        def __init__(self, age_ids: set[str], *, concurrent_id: uuid.UUID | None = None):
            self.age_ids = set(age_ids)
            self.concurrent_id = concurrent_id
            self.executed: list[tuple[str, tuple]] = []
            self.events: list[str] = []
            self.pg_today_args: list[date] = []
            self._in_tx = False

        @asynccontextmanager
        async def transaction(self):
            self._in_tx = True
            self.events.append("tx_enter")
            try:
                yield
            finally:
                self._in_tx = False
                self.events.append("tx_exit")

        async def fetch(self, sql, *args):
            assert self._in_tx is True, "조회 쿼리는 반드시 단일 트랜잭션 안에서 실행되어야 함"
            if "FROM knowledge_assertion" in sql:
                self.events.append("pg_active")
                assert len(args) == 1 and isinstance(args[0], date)
                self.pg_today_args.append(args[0])
                rows = [
                    {"assertion_id": active_1, "relation_type": "precedes", "subject_key": "D1", "object_key": "D2",
                     "source_doc_id": "D1", "evidence_version_id": ev},
                    {"assertion_id": active_2, "relation_type": "conflictsWith", "subject_key": "D1", "object_key": "D3",
                     "source_doc_id": "D1", "evidence_version_id": None},
                ]
                if self.concurrent_id is not None:
                    rows.append(
                        {"assertion_id": self.concurrent_id, "relation_type": "precedes", "subject_key": "D9",
                         "object_key": "D10", "source_doc_id": "D9", "evidence_version_id": ev}
                    )
                return rows
            self.events.append("age_ids")
            # 동시 게시 시뮬레이션: AGE 목록 조회 직후 concurrent_id 가 커밋된 상황
            if self.concurrent_id is not None:
                self.age_ids.add(str(self.concurrent_id))
                return [{"assertion_id": f'"{aid}"'} for aid in sorted(self.age_ids - {str(self.concurrent_id)})]
            return [{"assertion_id": f'"{aid}"'} for aid in sorted(self.age_ids)]

        async def execute(self, sql, *args):
            assert self._in_tx is True
            self.executed.append((sql, args))
            if "SET LOCAL search_path" in sql:
                self.events.append("set_search_path")
            elif "DELETE r" in sql:
                self.events.append("age_delete")
                for aid in json.loads(args[0])["assertion_ids"]:
                    self.age_ids.discard(aid)
            elif "pg_advisory_xact_lock" in sql:
                self.events.append("age_lock")
            elif "MERGE" in sql:
                self.events.append("age_merge")
                self.age_ids.add(json.loads(args[0])["assertion_id"])

    assert "(v.effective_to IS NULL OR v.effective_to >= {as_of})" in ACTIVE_ASSERTIONS_SQL
    assert "MERGE (s)-[r:PRECEDES {assertion_id: $assertion_id}]->(o)" in merge_edge_cypher_sql("rag_graph", "precedes")

    # 1. prune --dry-run 은 AGE 삭제 0건 + 단일 TX 내 age_ids 선조회 → pg_active 후조회 순서 고정
    conn = FakeMaintenanceConn({str(active_1), str(stale_1)})
    dry_prune = asyncio.run(prune_age_graph(conn, "rag_graph", dry_run=True, today=TODAY))
    assert dry_prune["stale_edges"] == 1 and dry_prune["pruned"] == 0
    assert str(stale_1) in conn.age_ids
    assert conn.events == ["tx_enter", "set_search_path", "age_ids", "pg_active", "tx_exit"]
    assert conn.pg_today_args == [TODAY]

    # 2. prune 실행 후 재실행 시 멱등(pruned == 0) + PG knowledge_assertion DELETE 0건
    conn.events.clear()
    real_prune = asyncio.run(prune_age_graph(conn, "rag_graph", dry_run=False, today=TODAY))
    assert real_prune["pruned"] == 1 and conn.age_ids == {str(active_1)}
    assert conn.events == ["tx_enter", "set_search_path", "age_ids", "pg_active", "age_delete", "tx_exit"]
    again_prune = asyncio.run(prune_age_graph(conn, "rag_graph", dry_run=False, today=TODAY))
    assert again_prune["stale_edges"] == 0 and again_prune["pruned"] == 0

    # 3. P2-1 동시 게시 레이스 방지: age_ids 조회 직후 커밋된 concurrent_id 는 prune/rebuild 에서 절대 삭제되지 않음
    concurrent = uuid.uuid4()
    conn_race = FakeMaintenanceConn({str(active_1), str(stale_1)}, concurrent_id=concurrent)
    race_prune = asyncio.run(prune_age_graph(conn_race, "rag_graph", dry_run=False, today=TODAY))
    assert race_prune["pruned"] == 1 and str(concurrent) in conn_race.age_ids and str(stale_1) not in conn_race.age_ids

    # 4. rebuild --dry-run 은 쓰기 0건, 실제 rebuild 후 재실행 시 멱등 + 동일 TX 순서 고정
    conn2 = FakeMaintenanceConn({str(stale_1)})
    dry_reb = asyncio.run(rebuild_age_graph(conn2, "rag_graph", dry_run=True, today=TODAY))
    assert dry_reb["active_assertions"] == 2 and dry_reb["stale_edges"] == 1 and dry_reb["merged"] == 0 and dry_reb["pruned"] == 0
    assert conn2.age_ids == {str(stale_1)}
    assert conn2.events == ["tx_enter", "set_search_path", "age_ids", "pg_active", "tx_exit"]

    conn2.events.clear()
    real_reb = asyncio.run(rebuild_age_graph(conn2, "rag_graph", dry_run=False, today=TODAY))
    assert real_reb["pruned"] == 1 and real_reb["merged"] == 2
    assert conn2.age_ids == {str(active_1), str(active_2)}
    assert conn2.events[:6] == ["tx_enter", "set_search_path", "age_ids", "pg_active", "age_delete", "age_lock"]
    lock_keys = [args[0] for sql, args in conn2.executed if "pg_advisory_xact_lock" in sql]
    assert lock_keys == ["rag_graph:Doc:D1", "rag_graph:Doc:D2", "rag_graph:Doc:D3"]
    again_reb = asyncio.run(rebuild_age_graph(conn2, "rag_graph", dry_run=False, today=TODAY))
    assert again_reb["stale_edges"] == 0 and again_reb["pruned"] == 0 and again_reb["merged"] == 2
    assert all("DELETE FROM knowledge_assertion" not in sql for sql, _ in (*conn.executed, *conn2.executed))
    assert all("LOAD 'age'" not in sql for sql, _ in (*conn.executed, *conn2.executed))


def test_age_graph_store_with_document_store_enforces_acl_and_avoids_limit_starvation():
    aid_hr, aid_pub = uuid.uuid4(), uuid.uuid4()
    seen_limits: list[int] = []

    class FakeConn:
        def is_in_transaction(self):
            return False

        @asynccontextmanager
        async def transaction(self, *, readonly=False):
            yield

        async def execute(self, sql, *args):
            pass

        async def fetch(self, sql, *args):
            seen_limits.append(json.loads(args[0])["limit"])
            # 권한 밖 HR 간선이 공개 간선보다 앞 순번에 있어도 limit=1 굶주림 없이 공개 간선을 반환해야 함
            return [
                {"assertion_id": f'"{aid_hr}"', "subject_key": '"D1"', "object_key": '"D-HR"',
                 "source_doc_id": '"D-HR"', "evidence_version_id": "null"},
                {"assertion_id": f'"{aid_pub}"', "subject_key": '"D1"', "object_key": '"D-PUB"',
                 "source_doc_id": '"D1"', "evidence_version_id": "null"},
            ]

    class FakePool:
        @asynccontextmanager
        async def acquire(self):
            yield FakeConn()

    class StubStore:
        async def verify_assertions(self, flt, assertion_ids):
            assert assertion_ids == [aid_hr, aid_pub]
            return {
                aid_pub: GraphEdge("precedes", "D1", "D-PUB", None, "D1", None, aid_pub),
            }

    store = AgeGraphStore(FakePool(), "rag_graph", timeout_ms=1500, store=StubStore())
    flt = access_filter(default_reader(HR), ["base", "it_service"], TODAY, gate=Gate.READ)
    edges = asyncio.run(store.step_edges(flt, ["D1"], relation_type="precedes", direction="out", limit=1))
    assert seen_limits == [1024]
    assert edges == [GraphEdge("precedes", "D1", "D-PUB", None, "D1", None, aid_pub)]
