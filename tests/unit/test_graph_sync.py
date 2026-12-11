"""쓰기 측 그래프 투영 포트(`GraphSync` · `PgGraphSync`) 단위 시험."""
import asyncio
import uuid

from rag_pipeline.graph_sync import PgGraphSync, SyncedEdge
from rag_pipeline.worker import Worker


class FakeConn:
    def __init__(self, titles: dict[str, str] | None = None, ids: list[uuid.UUID] | None = None):
        self.titles = titles or {}
        self.ids = list(ids or [])
        self.calls: list[tuple[str, tuple]] = []

    async def fetch(self, sql: str, *args):
        self.calls.append((sql, args))
        if "FROM document" in sql:
            return [{"doc_id": d, "title": self.titles[d]} for d in args[0] if d in self.titles]
        rel_types, subj_keys, _, obj_keys, *_ = args
        assert len(self.ids) == len(rel_types)
        return [
            {
                "assertion_id": aid,
                "relation_type": rt,
                "subject_key": sk,
                "object_key": ok,
            }
            for aid, rt, sk, ok in zip(self.ids, rel_types, subj_keys, obj_keys)
        ]


def test_pg_graph_sync_skips_grade_a_without_db_queries():
    conn = FakeConn()
    vid = uuid.uuid4()
    head = {"doc_id": "IT-FIN-001", "step_next": ["IT-FIN-002"]}
    doc = {"security_level": "A", "allowed_depts": ["FIN"]}

    out = asyncio.run(PgGraphSync().sync_rule_edges(conn, head, vid, doc))

    assert out == []
    assert conn.calls == []


def test_pg_graph_sync_skips_empty_edges_without_title_query():
    conn = FakeConn()
    vid = uuid.uuid4()
    head = {"doc_id": "IT-FIN-001"}
    doc = {"security_level": "C", "allowed_depts": ["ALL_EMP"]}

    out = asyncio.run(PgGraphSync().sync_rule_edges(conn, head, vid, doc))

    assert out == []
    assert conn.calls == []


def test_pg_graph_sync_inserts_via_unnest_returning_assertion_ids():
    a1, a2 = uuid.uuid4(), uuid.uuid4()
    vid = uuid.uuid4()
    long_title = "가" * 200
    conn = FakeConn(titles={"IT-FIN-001": long_title, "FORM-001": "지출 서식"}, ids=[a1, a2])
    head = {"doc_id": "IT-FIN-001", "step_next": ["IT-FIN-002"], "required_form_id": "FORM-001"}
    doc = {"security_level": "B", "allowed_depts": ("FIN", "OPS")}

    out = asyncio.run(PgGraphSync().sync_rule_edges(conn, head, vid, doc))

    assert len(conn.calls) == 2
    insert_sql, args = conn.calls[1]
    assert "FROM unnest(" in insert_sql
    assert "RETURNING assertion_id, relation_type, subject_key, object_key" in insert_sql
    rel_types, subj_keys, subj_names, obj_keys, obj_names, src_doc, ev_vid, sec, allowed = args
    assert rel_types == ["precedes", "requiresForm"]
    assert subj_keys == ["IT-FIN-001", "IT-FIN-001"]
    assert subj_names == ["가" * 128, "가" * 128]
    assert obj_keys == ["IT-FIN-002", "FORM-001"]
    assert obj_names == ["IT-FIN-002", "지출 서식"]
    assert (src_doc, ev_vid, sec, allowed) == ("IT-FIN-001", vid, "B", ["FIN", "OPS"])
    assert out == [
        SyncedEdge(a1, "precedes", "IT-FIN-001", "IT-FIN-002", "IT-FIN-001", vid),
        SyncedEdge(a2, "requiresForm", "IT-FIN-001", "FORM-001", "IT-FIN-001", vid),
    ]


def test_worker_defaults_to_pg_graph_sync_and_delegates_edges():
    seen = []
    vid = uuid.uuid4()
    expected = [SyncedEdge(uuid.uuid4(), "precedes", "D1", "D2", "D1", vid)]

    class StubGraphSync:
        async def sync_rule_edges(self, conn, head, v, doc):
            seen.append((conn, head, v, doc))
            return expected

    default_worker = Worker(None, None, None, None)
    assert isinstance(default_worker.graph_sync, PgGraphSync)

    custom_worker = Worker(None, None, None, None, graph_sync=StubGraphSync())
    out = asyncio.run(custom_worker._edges("CONN", {"doc_id": "D1"}, vid, {"security_level": "C"}))
    assert out == expected
    assert seen == [("CONN", {"doc_id": "D1"}, vid, {"security_level": "C"})]
