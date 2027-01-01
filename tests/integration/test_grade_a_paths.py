"""사원 · 신입 · 겸직 사원이 자기 부서 A급에 닿던 길 열셋이 모두 닫혔는지, 부서 관리자에게는 열려 있는지(서비스 기획서 v2.0 46줄).

부서마다 문서 셋: `ZA` 는 지금 A급이고 옛 판의 머리말은 C급, `ZC` 는 지금 C급이고 옛 판이 A급, `ZD` 는 C급이고 흐름도가 `ZA` 를 가리킴. `ZB` 는 B급(한시로 받은 사람에게 그 부서가 정말 열렸는지).
열셋째 길인 MCP 는 REST 의 검색 · 답변과 같은 함수를 부름.
"""
import ast
import asyncio
import json
from datetime import UTC, date, datetime
from pathlib import Path
from uuid import UUID

import asyncpg
import pytest
from integration_accounts import ACCOUNTS, LOGIN
from integration_common import fake_vec
from requester import headers, install

from readers import default_reader
from rag_api.audit.later import drain
from rag_shared.auth_context import AuthContext
from rag_shared.tokenize import tsv_source

STAFF = {"사원": ("lgl", "LGL"), "신입": ("ops_newhire", "OPS"), "겸직 사원": ("pln", "SLS")}
MANAGER = ("inf", "INF")
LENT = {"한시 사원": ("eng", "LGL"), "한시 부서 관리자": ("fin", "INF")}  # 문서의 부서를 한시로 받은 다른 부서 사람
WORDS = "인수합병 대상 명단 검토"
QA, DOCS, ADMIN_DOCS = "/api/v1/qa/answers", "/api/v1/documents", "/admin/v1/documents"


def _head(doc: str, dept: str, level: str, allowed: str) -> str:
    return (f"---\ndoc_id: {doc}\ntitle: {doc} 규정\ndoc_type: official_policy\nsource_tier: 1\nknowledge_pack: base\ndept_owner: {dept}\nsecurity_level: {level}\n"
            f"allowed_depts: [{allowed}]\neffective_from: 2026-01-01\nreview_reason: null\n---\n")


async def _add(conn, doc: str, dept: str, level: str, versions: list[tuple]) -> None:
    allowed = "ALL_EMP" if level == "C" else dept
    await conn.execute("INSERT INTO document (doc_id, title, doc_type, source_tier, knowledge_pack, dept_owner, allowed_depts, security_level)"
                       " VALUES ($1::varchar, $1::varchar || ' 규정', 'official_policy', 1, 'base', $2, $3, $4)", doc, dept, [allowed], level)
    for tag, status, head_level, words in versions:
        current, text = status == "active", f"{words} 표지 {doc} {tag}"
        head = _head(doc, dept, head_level, "ALL_EMP" if head_level == "C" else dept)
        uploader = await conn.fetchval("SELECT user_id FROM user_account WHERE login_id = $1", _login_of(dept)) if status == "rejected" else None
        vid = await conn.fetchval("INSERT INTO document_version (doc_id, doc_version, raw_markdown, content_hash, version_status, effective_from, effective_to, uploaded_by, source_format)"
                                  " VALUES ($1, $2, $3, $4, $5, '2026-01-01', $6, $7, $8) RETURNING version_id", doc, tag, f"{head}# {doc}\n\n### 제1조\n{text}\n", "0" * 64, status,
                                  date(2026, 5, 31) if status == "archived" else None, uploader, "pdf" if uploader else "md")
        if status != "rejected":
            await conn.execute(f"INSERT INTO {'chunk' if current else 'chunk_history'} (chunk_id, doc_id, version_id, chunk_index, section_path, content, tsv, embedding)"
                               " VALUES ($1, $2, $3, 1, '제1조', $4, to_tsvector('simple', $5), $6::halfvec)", f"{doc}::{tag}::c001", doc, vid, text,
                               tsv_source(f"{doc} 규정", "제1조", text), str(fake_vec(text)))
        if current:
            await conn.execute("UPDATE document SET current_version_id = $1 WHERE doc_id = $2", vid, doc)


def _login_of(dept: str) -> str:
    return LOGIN[next(key for key, home in (*STAFF.values(), MANAGER) if home == dept)]


@pytest.fixture(scope="module", autouse=True)
def documents(test_dsn):
    async def run(fn):
        conn = await asyncpg.connect(test_dsn)
        try:
            await fn(conn)
        finally:
            await conn.close()

    async def seed(conn):
        for _, dept in (*STAFF.values(), MANAGER):
            await _add(conn, f"ZA-{dept}", dept, "A", [("v2.0", "active", "A", WORDS), ("v1.0", "archived", "C", WORDS), ("v3.0", "rejected", "A", WORDS)])
            await _add(conn, f"ZC-{dept}", dept, "C", [("v2.0", "active", "C", "회의실 예약"), ("v1.0", "archived", "A", WORDS)])
            await _add(conn, f"ZD-{dept}", dept, "C", [("v1.0", "active", "C", "출입증 발급")])
            await _add(conn, f"ZB-{dept}", dept, "B", [("v1.0", "active", "B", "주차 안내")])
            await conn.execute("INSERT INTO knowledge_assertion (relation_type, subject_key, subject_name, object_key, object_name, condition_json, source_doc_id,"
                               " evidence_version_id, security_level, allowed_depts, status) SELECT 'precedes', doc_id, doc_id, $2::varchar, $2::varchar, '{}', doc_id, current_version_id, 'C',"
                               " ARRAY['ALL_EMP'], 'approved' FROM document WHERE doc_id = $1", f"ZD-{dept}", f"ZA-{dept}")

    async def clear(conn):
        for sql in ("DELETE FROM answer_feedback WHERE query_text = '길 시험'", "DELETE FROM knowledge_assertion WHERE source_doc_id LIKE 'ZD-%'",
                    "UPDATE document SET current_version_id = NULL WHERE doc_id ~ '^Z[ABCD]-'", "DELETE FROM chunk WHERE doc_id ~ '^Z[ABCD]-'",
                    "DELETE FROM chunk_history WHERE doc_id ~ '^Z[ABCD]-'", "DELETE FROM document_version WHERE doc_id ~ '^Z[ABCD]-'", "DELETE FROM document WHERE doc_id ~ '^Z[ABCD]-'"):
            await conn.execute(sql)
    asyncio.run(run(seed))
    yield
    asyncio.run(run(clear))


class Caller:
    """한 사람. `a` · `c` · `d` 는 그 부서의 문서 셋."""
    def __init__(self, client, conn, key: str, dept: str):
        self.client, self.conn, self.login = client, conn, LOGIN[key]
        self.a, self.c, self.d = (f"Z{kind}-{dept}" for kind in "ACD")
        self.role = ACCOUNTS[key].role

    async def get(self, path: str, **params):
        return await self.client.get(path, params=params, headers=headers(self.login))

    async def post(self, path: str, body: dict):
        return await self.client.post(path, json=body, headers=headers(self.login))

    async def denied(self, doc: str) -> str | None:
        """그 문서로 남은 마지막 `acl_denied` 의 까닭."""
        await drain()
        return await self.conn.fetchval("SELECT l.detail_json->>'reason' FROM auth_audit_log l JOIN user_account u ON u.user_id = l.actor_user_id WHERE u.login_id = $1"
                                        " AND l.action = 'acl_denied' AND l.detail_json->>'doc_id' = $2 ORDER BY l.created_at DESC LIMIT 1", self.login, doc)


async def search(me):
    return me.a in (await me.post("/api/v1/search/documents", {"query": WORDS, "limit": 30})).text


async def answer(me):
    return me.a in (await me.post(QA, {"question": WORDS})).text


async def answer_from_picked_document(me):
    r = await me.post(QA, {"question": WORDS, "doc_ids": [me.a]})
    return r.status_code == 200 and me.a in r.text


async def original(me):
    r = await me.get(f"{DOCS}/{me.a}")
    assert r.status_code == 200 or (r.status_code, await me.denied(me.a)) == (404, "grade_a_denied")
    return r.status_code == 200


async def older_version_of_a_grade_a_document(me):
    return (await me.get(f"{DOCS}/{me.a}", doc_version="v1.0")).status_code == 200


async def version_that_was_grade_a(me):
    r = await me.get(f"{DOCS}/{me.c}", doc_version="v1.0")
    assert r.status_code == 200 or (r.status_code, await me.denied(me.c)) == (404, "grade_a_denied")
    return r.status_code == 200


async def list_of_versions(me):
    r = await me.get(f"{DOCS}/{me.c}")
    assert r.status_code == 200
    return "v1.0" in {v["doc_version"] for v in r.json()["versions"]}


async def workflow_title(me):
    r = await me.get(f"{DOCS}/{me.d}")
    assert r.status_code == 200
    return me.a in json.dumps(r.json()["workflow"], ensure_ascii=False)


async def upload_of_a_new_version(me):
    from rag_pipeline.ingestion import DocInfo, _can_see
    me_row = await me.conn.fetchrow("SELECT dept_code, extra_depts FROM user_account WHERE login_id = $1", me.login)
    doc = await me.conn.fetchrow("SELECT dept_owner, allowed_depts, security_level FROM document WHERE doc_id = $1", me.a)
    ctx = AuthContext(principal_type="user", user_id=UUID(int=1), status="ACTIVE", role=me.role.upper(), dept_code=me_row["dept_code"], extra_depts=list(me_row["extra_depts"]),
                      active_pack="it_service", snapshot_at=datetime.now(UTC))
    return _can_see(default_reader(ctx), DocInfo(doc["dept_owner"], tuple(doc["allowed_depts"]), doc["security_level"]))


async def text_of_ones_own_rejected_version(me):
    vid = await me.conn.fetchval("SELECT version_id FROM document_version WHERE doc_id = $1 AND doc_version = 'v3.0'", me.a)
    r = await me.get(f"{ADMIN_DOCS}/{me.a}/versions/{vid}/markdown")
    assert r.status_code == 200 or (r.status_code, await me.denied(me.a)) == (404, "grade_a_denied")
    return r.status_code == 200


PATHS = [search, answer, answer_from_picked_document, original, older_version_of_a_grade_a_document, version_that_was_grade_a, list_of_versions, workflow_title,
         upload_of_a_new_version, text_of_ones_own_rejected_version]


@pytest.mark.parametrize("path", PATHS, ids=lambda path: path.__name__)
def test_grade_a_of_ones_own_department_is_closed_to_staff_and_open_to_the_manager(api, monkeypatch, path):
    install(monkeypatch)
    found = {}

    async def run(client, conn):
        for name, (key, dept) in {**STAFF, "부서 관리자": MANAGER}.items():
            found[name] = await path(Caller(client, conn, key, dept))
    api(run)
    assert found == {**dict.fromkeys(STAFF, False), "부서 관리자": True}


@pytest.mark.parametrize("path", PATHS, ids=lambda path: path.__name__)
def test_a_department_opened_for_a_time_does_not_open_its_grade_a(api, monkeypatch, path):
    install(monkeypatch)

    async def run(client, conn):
        for name, (key, dept) in LENT.items():
            me = Caller(client, conn, key, dept)
            await conn.execute("INSERT INTO user_dept_grant (user_id, dept_code, valid_until) SELECT user_id, $2, '2099-01-01' FROM user_account WHERE login_id = $1", me.login, dept)
            try:
                assert ((await me.get(f"{DOCS}/ZB-{dept}")).status_code, await path(me)) == (200, False), name
            finally:
                await conn.execute("DELETE FROM user_dept_grant")
    api(run)


def test_a_report_tells_the_reporter_nothing_about_a_citation(api, monkeypatch):
    """신고 인용의 두 길(지금 A급, A급이던 판). 인용은 검수자가 판정하도록 저장하고, 답은 없는 문서를 인용한 것과 같음."""
    install(monkeypatch)

    async def run(client, conn):
        for key, dept in STAFF.values():
            me, answers = Caller(client, conn, key, dept), []
            for chunk in (f"{me.a}::v2.0::c001", f"{me.c}::v1.0::c001", "ZZ-NONE::v1.0::c001"):
                r = await me.post("/api/v1/feedback", {"feedback_type": "error_report", "question": "길 시험", "cited_chunk_ids": [chunk]})
                answers.append((r.status_code, {name: value for name, value in r.json().items() if name not in ("feedback_id", "trace_id")}))
            assert answers == [(201, {"warnings": []})] * 3
    api(run)


def test_mcp_search_and_answers_go_through_the_same_two_functions():
    """열셋째 길. 도구가 다른 함수를 부르게 되면 이 표에 길을 더함. 실제로 부르는 시험은 `test_mcp_search` · `test_mcp_qa`(`mcp` 가 있는 환경)."""
    adapters = Path(__file__).parents[2] / "apps/rag_api/adapters"
    called = [{n.value.func.id for n in ast.walk(ast.parse((adapters / name).read_text(encoding="utf-8"))) if isinstance(n, ast.Await) and isinstance(n.value, ast.Call)
               and isinstance(n.value.func, ast.Name) and n.value.func.id.startswith("run_")} for name in ("mcp/endpoint.py", "rest/public.py")]
    assert called[0] == {"run_search", "run_qa"} <= called[1]
