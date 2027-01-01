"""검색을 HTTP 로(검색 API 계획 4.2). 시드 계정을 요청자로 넣어(requester.py) 검색. 앱은 conftest 의 `api`(가짜 임베더)로 띄움.
볼 수 있는 문서는 test_retrieve 의 표(시험 문서로 적은 열람 표)를 씀."""
import json

import pytest
from integration_accounts import LOGIN
from integration_common import CURRENT_LAWS, FakeEmbedder, fake_vec
from requester import headers, install
from test_retrieve import ALL_EMP, PUBLIC

from rag_api.knowledge_engine import pg_backend
from rag_api.settings import ontology
from rag_shared.policy_settings import DEFAULTS
from rag_shared.source_check import security_level
from rag_shared.tokenize import tokenize_ko

COOPERATION_REQUEST = DEFAULTS["answer_texts"].cooperation_request

# 시험 동안만: 표준 양식 두 건(PUBLIC 하나·FIN 하나)과 SLS 문서 하나(겸직 SLS 인 pln@ 만 볼 수 있음)
TEMP = {"T-PUB": ("standard_template", None), "T-FIN": ("standard_template", None), "T-LGL": (None, ["SLS"])}
REQUESTERS = {  # 이름 → (시드 계정 이메일, 볼 수 있는 현행 문서)
    "anonymous": (None, PUBLIC), "pending": (LOGIN["pending"], PUBLIC),
    "hr": (LOGIN["hr"], ALL_EMP | {"T-HR", "T-HR-SAL"}), "fin": (LOGIN["fin"], ALL_EMP | {"T-FIN"}),
    "pln_sls": (LOGIN["pln"], ALL_EMP | {"T-LGL"}),
    "admin": (LOGIN["admin"], ALL_EMP),
}


@pytest.fixture(autouse=True)
def _requester(monkeypatch):
    install(monkeypatch)  # 로그인 대신 요청자 정보를 바꿔 끼워 넣음(requester.py)


async def search(client, email, **body):
    return await client.post("/api/v1/search/documents", json={"limit": 30, **body}, headers=headers(email))


def test_no_document_outside_acl_per_requester(api):
    async def run(client, conn):
        old = {r["doc_id"]: (r["doc_type"], r["allowed_depts"]) for r in await conn.fetch(
            "SELECT doc_id, doc_type, allowed_depts FROM document WHERE doc_id = ANY($1::text[])", list(TEMP))}
        # 보안 등급은 허용 부서와 짝(v2.1 제약)이라 허용 부서를 바꿀 때 같이 바꿈
        try:
            for doc_id, (doc_type, allowed) in TEMP.items():
                await conn.execute("UPDATE document SET doc_type = coalesce($2, doc_type), allowed_depts = coalesce($3, allowed_depts),"
                                   " security_level = coalesce($4, security_level) WHERE doc_id = $1", doc_id, doc_type, allowed,
                                   security_level({"allowed_depts": allowed}) if allowed else None)
            for who, (email, visible) in REQUESTERS.items():
                r = await search(client, email, query="회사 규정 출장비 정산 기준")
                assert r.status_code == 200, who
                body = r.json()
                docs = {d["doc_id"] for d in body["documents"]}
                templates = {d["doc_id"] for d in body["reference_templates"]}
                snippet_docs = {s["chunk_id"].split("::")[0] for d in body["documents"] + body["reference_templates"]
                                for s in d["snippets"]}
                # 볼 수 있는 현행 청크가 상한(20) 안이라 볼 수 있는 문서가 모두 나오고, 그 밖은 0건
                assert docs | templates == visible and snippet_docs <= visible, who
                assert templates == visible & {"T-PUB", "T-FIN"} and body["total"] == len(docs), who
                assert all(d["doc_type"] == "standard_template" for d in body["reference_templates"]), who
        finally:
            for doc_id, (doc_type, allowed) in old.items():
                await conn.execute("UPDATE document SET doc_type = $2, allowed_depts = $3, security_level = $4 WHERE doc_id = $1",
                                   doc_id, doc_type, allowed, security_level({"allowed_depts": list(allowed)}))
    api(run)


def test_benchmark_reference_is_listed_as_a_reference_only_when_asked(api):
    """T-BENCH(외부 참고 사례, benchmark 팩, PUBLIC): include_benchmark 일 때만 나오고, documents·total·reference_templates 가 아니라 reference_cases 로."""
    async def run(client, conn):
        q = "공공기관 출장비 정산 기준 참고 자료"
        off = (await search(client, None, query=q)).json()
        on = (await search(client, None, query=q, include_benchmark=True)).json()
        only = (await search(client, None, query=q, include_benchmark=True, doc_types=["official_policy"])).json()
        ids = lambda r, key: {d["doc_id"] for d in r[key]}  # noqa: E731
        assert off["reference_cases"] == [] and "T-BENCH" not in ids(off, "documents") | ids(off, "reference_templates")  # 요청하지 않으면 어디에도 없음
        assert ids(on, "reference_cases") == {"T-BENCH"} and {d["doc_type"] for d in on["reference_cases"]} == {"benchmark_reference"}
        assert "T-BENCH" not in ids(on, "documents") | ids(on, "reference_templates")
        assert ids(on, "documents") == ids(off, "documents") and on["total"] == off["total"] == len(ids(off, "documents"))
        assert on["reference_templates"] == off["reference_templates"]  # 켜도 표준 양식 목록은 그대로
        assert {d["doc_type"] for d in on["reference_templates"]} <= {"standard_template"}
        assert ids(only, "reference_cases") == {"T-BENCH"}  # 유형을 사규로 좁혀도 참고 목록들은 따로 옴
        assert {d["doc_type"] for d in only["documents"]} == {"official_policy"} and "T-BENCH" not in ids(only, "documents")
    api(run)


@pytest.mark.parametrize("who, dept_filter, query, notices", [
    ("fin", ["HR"], "인사 규정", ["T-HR"]),       # ACTIVE 비ADMIN·0건 → 볼 수 없는 존재 공개 문서
    ("hr", ["FIN"], "재무 규정", ["T-FIN"]),
    ("fin", [], "인사 규정", ["T-HR"]),          # 결과가 있어도 안내(7차 회신 2.3절)
    ("admin", ["CX"], "인사 규정", ["T-HR", "T-FIN"]),          # 기본값에서 COMMON ADMIN 도 HR · FIN 전용 B급은 못 봄 → 존재 공개 안내(12-31 사용자)
    ("anonymous", ["HR"], "인사 규정", []),      # 비로그인·승인 전도 아님
    ("pending", ["HR"], "인사 규정", [])])
def test_discoverable_notice_only_for_active_non_admin(api, who, dept_filter, query, notices):
    async def run(client, conn):
        r = (await search(client, REQUESTERS[who][0], query=query, dept_filter=dept_filter)).json()
        names = {row["dept_code"]: row["name"] for row in await conn.fetch(
            "SELECT dept_code, coalesce(pack_labels_json->>'it_service', default_name) AS name FROM department")}
        assert (r["total"] == 0) == bool(dept_filter)  # 부서 필터로 0건을 만듦
        assert {d["doc_id"] for d in r["documents"] + r["reference_templates"]} <= REQUESTERS[who][1]  # 안내 문서는 결과에 없음
        assert [n["title"] for n in r["notices"]] == [{"T-HR": "인사 규정", "T-FIN": "재무 규정"}[d] for d in notices]
        for n in r["notices"]:
            assert n == {"kind": "discoverable", "title": n["title"], "dept_owner": n["dept_owner"],
                         "dept_name": names[n["dept_owner"]], "text": COOPERATION_REQUEST.format(dept_name=names[n["dept_owner"]], dept_owner=n["dept_owner"])}
    api(run)


def test_embedding_failure_is_200_is_fallback(api):
    async def run(client, conn):
        r = await search(client, LOGIN["fin"], query="출장비 정산 기준")
        body = r.json()
        assert r.status_code == 200 and body["status"] == {"complete": True, "is_fallback": True,
                                                           "reason_codes": ["EMBEDDING_UNAVAILABLE"]}
        assert body["documents"]  # 키워드 채널만으로 찾음
    api(run, embedder=FakeEmbedder(fail=ConnectionError("임베딩 서버 없음")))


def test_term_card_and_concepts_from_test_dictionary(api):
    async def run(client, conn):
        body = (await search(client, LOGIN["fin"], query="시험약어")).json()  # 시험용 개념(tests/fixtures/retrieval_docs.json)의 동의어
        assert [(c["concept_id"], c["matched_text"], c["dept_owner"]) for c in body["term_cards"]] == [
            ("CON-XX-901", "시험약어", "FIN")]
        assert {"concept_id": "CON-XX-901", "canonical_term": "시험개념어"} in body["concepts"]
        assert body["status"]["is_fallback"] is False
    api(run)


def test_term_card_owners_are_grouped_by_actual_departments(api):
    legacy = "CON-OWNER-002"
    rows = [("CON-OWNER-001", "COMMON"), (legacy, None), ("CON-OWNER-003", "CX"),
            ("CON-OWNER-004", "PLN"), ("CON-OWNER-005", "SLS")]

    async def run(client, conn):
        ids = [cid for cid, _ in rows]
        manager = LOGIN["inf"]
        previous = await conn.fetchval("SELECT extra_depts FROM user_account WHERE login_id = $1", manager)
        try:
            await conn.executemany(
                "INSERT INTO ontology_concept (concept_id, canonical_term, dept_owner, description, knowledge_pack,"
                " security_level, allowed_depts, status, is_active)"
                " VALUES ($1, '정렬시험어', $2, '시험', 'base', 'D', ARRAY['PUBLIC'], 'approved', TRUE)", rows)
            await conn.execute("UPDATE user_account SET extra_depts = ARRAY['SLS','COMMON'] WHERE login_id = $1", manager)
            fingerprint = await conn.fetchval(ontology.FINGERPRINT_SQL)
            assert await ontology.reload_if_changed(conn)
            assert ontology.current().fingerprint == fingerprint
            assert not await ontology.reload_if_changed(conn)

            expected = {
                None: [0, 1, 2, 3, 4],
                LOGIN["pln"]: [3, 4, 0, 1, 2],
                manager: [4, 0, 1, 2, 3],
            }
            for login, order in expected.items():
                response = await search(client, login, query="정렬시험어")
                assert response.status_code == 200
                cards = response.json()["term_cards"]
                assert [(c["concept_id"], c["dept_owner"]) for c in cards] == [
                    (rows[i][0], rows[i][1] or "COMMON") for i in order]
            assert await conn.fetchval("SELECT dept_owner FROM ontology_concept WHERE concept_id = $1", legacy) is None
        finally:
            await conn.execute("UPDATE user_account SET extra_depts = $2 WHERE login_id = $1", manager, previous)
            await conn.execute("DELETE FROM ontology_concept WHERE concept_id = ANY($1::text[])", ids)
            await ontology.reload_if_changed(conn)

    api(run)


def test_concepts_follow_the_requesters_visible_set(api):
    """경계 계약 2.7: 개념도 문서와 같은 열람 집합으로 거름. 비로그인·승인 전은 C급(시드 CON-FIN-001 의 동의어 "지결")의
    용어 카드·개념 칩이 없고 D급(시험 개념 CON-T-001)은 있음. 승인 사용자는 C급을 씀. B급(시드 CON-HR-002B)은 HR·ADMIN 만."""
    async def run(client, conn):
        async def ids(email, query):
            body = (await search(client, email, query=query)).json()
            return {c["concept_id"] for c in body["term_cards"]}, {c["concept_id"] for c in body["concepts"]}
        for who in (None, LOGIN["pending"]):
            assert await ids(who, "지결") == (set(), set()), who
            assert await ids(who, "출장여비") == ({"CON-T-001"}, {"CON-T-001"}), who
        assert await ids(LOGIN["fin"], "지결") == ({"CON-FIN-001"}, {"CON-FIN-001"})
        for who, sees in ((None, False), (LOGIN["fin"], False), (LOGIN["hr"], True), (LOGIN["admin"], False)):
            cards, chips = await ids(who, "연봉밴드")
            assert ("CON-HR-002B" in cards, "CON-HR-002B" in chips) == (sees, sees), who
    api(run)


def test_related_laws_on_the_first_page_only_and_same_for_everyone(api):
    """관련 법령(참고, 경계 계약 4.15): 같은 검색어면 비로그인·다른 부서 직원이 같은 법령. 사내 결과·건수와 섞이지 않고 다음 쪽은 빈 배열."""
    async def run(client, conn):
        seen = []
        for who in ("anonymous", "fin", "hr"):
            p1 = (await search(client, REQUESTERS[who][0], query="출장비 정산 기준", limit=1)).json()
            laws = p1["related_laws"]
            assert len(laws) == 3 and {(x["doc_code"], x["law_version"]) for x in laws} <= CURRENT_LAWS, who
            assert all(set(x) == {"doc_code", "title", "law_version", "section_path", "text", "effective_from"} for x in laws), who
            rest = json.dumps({k: v for k, v in p1.items() if k != "related_laws"}, ensure_ascii=False)
            assert "LAW-T" not in rest and "시험법" not in rest, who  # documents·total·참고 목록에 없음
            assert p1["next_cursor"]
            p2 = (await search(client, REQUESTERS[who][0], query="출장비 정산 기준", limit=1, cursor=p1["next_cursor"])).json()
            assert p2["related_laws"] == [] and p2["documents"], who
            seen.append(laws)
        assert seen[0] == seen[1] == seen[2]
    api(run)


def test_search_is_200_without_law_tables(api):
    """법령 표가 없는 DB(커밋된 db/init.sql)여도 검색은 200, 사내 결과는 그대로, related_laws 는 빈 배열(백엔드 결정)."""
    async def run(client, conn):
        await conn.execute("ALTER TABLE law_chunk RENAME TO law_chunk_off")
        try:
            r = await search(client, LOGIN["fin"], query="출장비 정산 기준")
            body = r.json()
            assert r.status_code == 200 and body["related_laws"] == [] and body["documents"]
            assert body["status"] == {"complete": True, "is_fallback": False, "reason_codes": []}
        finally:
            await conn.execute("ALTER TABLE law_chunk_off RENAME TO law_chunk")
    api(run)


def test_search_is_200_when_the_law_query_connection_drops(api, monkeypatch):
    """법령 질의 도중 그 연결의 백엔드가 끊기면 asyncpg 는 Transaction.__aexit__ 에서 InterfaceError(PostgresError 아님)를 냄.
    법령만 실패한 것이라 검색은 200, related_laws 는 빈 배열, 사내 결과는 그대로(search_documents.md 5절)."""
    real = pg_backend._vector_fetch

    async def vector_fetch(pool, template, *args, **kwargs):
        if template == pg_backend.LAW_VECTOR_SQL:
            async with pool.acquire() as conn, conn.transaction(readonly=True):
                await conn.execute("SELECT pg_terminate_backend(pg_backend_pid())")
        return await real(pool, template, *args, **kwargs)
    monkeypatch.setattr(pg_backend, "_vector_fetch", vector_fetch)

    async def run(client, conn):
        r = await search(client, LOGIN["fin"], query="출장비 정산 기준")
        body = r.json()
        assert r.status_code == 200 and body["related_laws"] == [] and body["documents"]
        assert body["status"] == {"complete": True, "is_fallback": False, "reason_codes": []}
    api(run)


def test_it_service_pack_benchmark_reference_excluded_unless_requested(api):
    """21·22차 회신: it_service 팩 소속 benchmark_reference 는 include_benchmark=false 기본 검색에서 doc_type 으로 0건,
    include_benchmark=true 검색에서만 reference_cases[] 로 반환되고 원문 열기(GET /documents)는 그대로 동작."""
    text = "IT서비스 업종 벤치마크 클라우드 운영 참고사례"

    async def run(client, conn):
        await conn.execute(
            "INSERT INTO document (doc_id, title, doc_type, source_tier, knowledge_pack, dept_owner, allowed_depts, security_level)"
            " VALUES ('T-ITS-BENCH', 'IT서비스 외부 참고사례', 'benchmark_reference', 2, 'it_service', 'COMMON', '{PUBLIC}', 'D')"
        )
        try:
            vid = await conn.fetchval(
                "INSERT INTO document_version (doc_id, doc_version, raw_markdown, content_hash, version_status)"
                " VALUES ('T-ITS-BENCH', 'v1.0', $1, $2, 'active') RETURNING version_id", text, "0" * 64
            )
            await conn.execute("UPDATE document SET current_version_id = $1 WHERE doc_id = 'T-ITS-BENCH'", vid)
            toks = " ".join(tokenize_ko(f"IT서비스 외부 참고사례\n{text}"))
            await conn.execute(
                "INSERT INTO chunk (chunk_id, doc_id, version_id, chunk_index, section_path, content, tsv, embedding)"
                " VALUES ('T-ITS-BENCH::v1.0::c001', 'T-ITS-BENCH', $1, 1, '제1조', $2, to_tsvector('simple', $3), $4::halfvec)",
                vid, text, toks, str(fake_vec(text))
            )
            ids = lambda r, key: {d["doc_id"] for d in r[key]}  # noqa: E731
            for who in (None, LOGIN["fin"]):
                off = (await search(client, who, query=text)).json()
                assert off["reference_cases"] == [], who
                assert "T-ITS-BENCH" not in ids(off, "documents") | ids(off, "reference_templates"), who
                on = (await search(client, who, query=text, include_benchmark=True)).json()
                assert "T-ITS-BENCH" in ids(on, "reference_cases"), who
                assert "T-ITS-BENCH" not in ids(on, "documents") | ids(on, "reference_templates"), who
            doc_resp = await client.get("/api/v1/documents/T-ITS-BENCH", headers=headers(LOGIN["fin"]))
            assert doc_resp.status_code == 200
        finally:
            await conn.execute("UPDATE document SET current_version_id = NULL WHERE doc_id = 'T-ITS-BENCH'")
            await conn.execute("DELETE FROM chunk WHERE doc_id = 'T-ITS-BENCH'")
            await conn.execute("DELETE FROM document_version WHERE doc_id = 'T-ITS-BENCH'")
            await conn.execute("DELETE FROM document WHERE doc_id = 'T-ITS-BENCH'")
    api(run)
