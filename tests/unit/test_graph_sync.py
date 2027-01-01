"""쓰기 측 그래프 투영 포트(`GraphSync` · `PgGraphSync`) 단위 시험."""
import asyncio
import uuid

from rag_pipeline.graph_sync import PgGraphSync, SyncedEdge
from rag_pipeline.worker import Worker


class FakeConn:
    def __init__(self, ids: list[uuid.UUID] | None = None):
        self.ids = list(ids or [])
        self.revoked: set[uuid.UUID] = set()
        self.calls: list[tuple[str, tuple]] = []

    async def fetch(self, sql: str, *args):
        if "FROM knowledge_assertion own" in sql:  # 등록된 충돌 쌍이 없음
            return []
        if "FROM law_reference" in sql or "object_reference_code AS code" in sql:  # 저장된 법령이 없음
            return []
        self.calls.append((sql, args))
        rel_types, subj_keys, obj_keys, *_ = args
        assert len(self.ids) == len(rel_types)
        return [
            {
                "assertion_id": aid,
                "relation_type": rt,
                "subject_key": sk,
                "object_key": ok,
                "is_active": aid not in self.revoked,
            }
            for aid, rt, sk, ok in zip(self.ids, rel_types, subj_keys, obj_keys)
        ]

    async def fetchval(self, sql: str, *args):  # 약칭 없음, 판의 본문
        return None if "pipeline_checkpoint" in sql else "본문"


def test_pg_graph_sync_skips_grade_a_without_db_queries():
    conn = FakeConn()
    vid = uuid.uuid4()
    head = {"doc_id": "IT-FIN-001", "step_next": ["IT-FIN-002"]}
    doc = {"security_level": "A", "allowed_depts": ["FIN"]}

    out = asyncio.run(PgGraphSync().sync_rule_edges(conn, head, vid, doc))

    assert out == []
    assert conn.calls == []


def test_pg_graph_sync_inserts_nothing_without_edges():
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
    conn = FakeConn(ids=[a1, a2])
    head = {"doc_id": "IT-FIN-001", "step_next": ["IT-FIN-002"], "required_form_id": "FORM-001"}
    doc = {"security_level": "B", "allowed_depts": ("FIN", "OPS")}

    out = asyncio.run(PgGraphSync().sync_rule_edges(conn, head, vid, doc))

    ((insert_sql, args),) = conn.calls  # 다른 문서의 제목을 읽지 않음(12차 5절 1: A급은 지식 표에서 완전 제외)
    assert "FROM unnest(" in insert_sql
    assert "RETURNING assertion_id, relation_type, subject_key, object_key" in insert_sql
    assert "SELECT u.relation_type, u.subject_key, u.subject_key, u.object_key, u.object_key," in insert_sql  # 이름 칸에도 문서 번호
    conn.ids, conn.revoked = [a1, a2], {a1}  # 사람이 거둔 것은 거둔 채로 들어가고 그래프에 넣지 않음
    assert [e.assertion_id for e in asyncio.run(PgGraphSync().sync_rule_edges(conn, head, vid, doc))] == [a2]
    rel_types, subj_keys, obj_keys, codes, src_doc, ev_vid, sec, allowed = args
    assert codes == [None, None]
    assert rel_types == ["precedes", "requiresForm"]
    assert subj_keys == ["IT-FIN-001", "IT-FIN-001"]
    assert obj_keys == ["IT-FIN-002", "FORM-001"]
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
