import asyncio
import hashlib
import json
from contextlib import asynccontextmanager

from rag_api.settings import ontology
from rag_shared import tokenize
from rag_shared.tokenize import current_dict_version, tokenize_ko


def row(concept_id, canonical, synonyms, pack="base"):
    return {"concept_id": concept_id, "canonical_term": canonical, "synonyms": synonyms,
            "related_doc_ids": ["XX-FIN-901"], "description": "설명", "dict_version": "v1.0", "knowledge_pack": pack, "dept_owner": None,
            "allowed_depts": ["ALL_EMP"], "security_level": "C", "status": "approved", "is_active": True, "source_doc_type": None}


class FakeConn:
    """asyncpg 연결 대신. 지문은 모든 열의 해시(실제 SQL 은 통합 시험 `test_ontology_fingerprint.py` 가 DB 로 봄)."""

    def __init__(self, rows):
        self.rows = rows
        self.fetches = 0
        self.in_tx = False

    def fingerprint(self):
        return hashlib.md5(json.dumps(self.rows, sort_keys=True).encode()).hexdigest() if self.rows else None

    async def fetchval(self, sql):
        if sql == ontology.DICT_VERSION_SQL:
            assert self.in_tx  # 판·행은 지문과 같은 스냅샷에서 읽음
            return ",".join(sorted({r["dict_version"] for r in self.rows})) or None
        assert sql == ontology.FINGERPRINT_SQL
        return self.fingerprint()

    async def fetch(self, sql):
        assert sql == ontology.CONCEPTS_SQL and self.in_tx
        self.fetches += 1
        return self.rows

    @asynccontextmanager
    async def transaction(self, **kw):
        assert kw == {"isolation": "repeatable_read", "readonly": True}
        self.in_tx = True
        yield
        self.in_tx = False


def test_load_compare_swap():
    ontology._current = None
    conn = FakeConn([row("CON-XX-901", "지출결의서", ["지결", "비용정산"]),
                     row("CON-XX-903", "계약서 사전검토", ["법무검토"]),
                     row("CON-XX-902", "운영 배포 승인", [], pack="it_service")])

    assert asyncio.run(ontology.reload_if_changed(conn)) is True  # 처음 올림
    d = ontology.current()
    assert d.fingerprint == conn.fingerprint()
    assert [c.concept_id for c in d.concepts] == ["CON-XX-901", "CON-XX-903", "CON-XX-902"]
    assert d.concepts[0].synonyms == ("지결", "비용정산") and d.concepts[2].knowledge_pack == "it_service"
    assert current_dict_version() == "v1.0"
    # 팩과 관계없이 모든 개념이 Kiwi 사전에 들어감
    assert tokenize_ko("계약서 사전검토와 운영 배포 승인") == ["계약서사전검토", "운영배포승인"]

    assert asyncio.run(ontology.reload_if_changed(conn)) is False  # 지문 같음 → 그대로
    assert conn.fetches == 1 and ontology.current() is d

    conn.rows = conn.rows + [row("CON-XX-905", "근태·휴가", ["반차"])]  # 지문 바뀜 → 다시 올림
    assert asyncio.run(ontology.reload_if_changed(conn)) is True
    assert ontology.current().fingerprint == conn.fingerprint() != d.fingerprint and conn.fetches == 2
    assert tokenize_ko("근태·휴가 근태휴가") == ["근태휴가", "근태휴가"]


def test_a_reload_that_changes_only_the_access_scope_does_not_rebuild_kiwi(monkeypatch):
    """문서 열람 값이 바뀌면 개념의 allowed_depts 만 바뀜: 새 값은 올리되 이벤트 루프를 1초 넘게 막는 Kiwi 재생성은 하지 않음."""
    built = []

    class CountingKiwi(tokenize.Kiwi):
        def __init__(self, *a, **k):
            built.append(1)
            super().__init__(*a, **k)
    monkeypatch.setattr(tokenize, "Kiwi", CountingKiwi)
    ontology._current = None
    conn = FakeConn([{**row("CON-XX-910", "열람시험개념", ["열람동의어"]), "allowed_depts": ["HR"], "security_level": "B"}])
    assert asyncio.run(ontology.reload_if_changed(conn)) is True
    assert ontology.current().concepts[0].security_level == "B"  # 질의 확장 조건(경계 계약 2.7)이 등급을 봄
    before = len(built)
    conn.rows = [{**conn.rows[0], "allowed_depts": ["FIN"], "description": "바뀐 설명", "knowledge_pack": "it_service"}]
    assert asyncio.run(ontology.reload_if_changed(conn)) is True  # 지문이 바뀌어 새 값이 올라감
    assert ontology.current().concepts[0].allowed_depts == ("FIN",) and ontology.current().concepts[0].description == "바뀐 설명"
    assert len(built) == before  # 용어가 그대로라 Kiwi 는 그대로
    conn.rows = [{**conn.rows[0], "synonyms": ["열람동의어", "새동의어"]}]
    assert asyncio.run(ontology.reload_if_changed(conn)) is True
    assert len(built) == before + 1  # 동의어가 바뀌면 다시 만듦
