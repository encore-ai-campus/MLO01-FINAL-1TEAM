import asyncio
from collections import Counter
from dataclasses import fields
from datetime import date, datetime

import asyncpg
import pytest
from fakes import TUNING, tuned
from integration_common import BOUNDARY_DAY, CURRENT_LAWS, DOCS, LAWS, FakeEmbedder, chunk_embed_text, fake_vec

from readers import default_reader
from rag_api.auth.context import AuthContext
from rag_api.knowledge_engine import term_stats
from rag_api.knowledge_engine.acl import access_filter, active_packs
from rag_api.knowledge_engine.pg_backend import PgKeywordIndex, PgLawIndex, PgVectorIndex, build_pg_search
from rag_api.knowledge_engine.types import DiscoverHint, GraphQuery, RetrievalQuery
from rag_api.settings import ontology
from rag_api.shared.config import Config
from rag_shared.policy.protection import Gate
from rag_shared.tokenize import tokenize_ko

NOW = datetime(2026, 11, 21)
TODAY = date(2026, 11, 25)  # 현행 판 조건의 오늘(시험 문서는 종료일이 없어 어느 날이든 같음)


def user(status, dept, extra=(), role="EMPLOYEE"):
    return AuthContext(principal_type="user", status=status, dept_code=dept, extra_depts=list(extra), role=role,
                       active_pack="it_service", snapshot_at=NOW)


REQUESTERS = {
    "anonymous": AuthContext(principal_type="anonymous", active_pack="it_service", snapshot_at=NOW),
    "pending": user("PENDING", "HR"),
    "revision": user("REVISION_REQ", "LGL"),
    "rejected": user("REJECTED", "FIN"),
    "hr": user("ACTIVE", "HR"),
    "fin_hr": user("ACTIVE", "FIN", extra=["HR"]),
    "admin": user("ACTIVE", "COMMON", role="ADMIN"),
    "system": AuthContext(principal_type="system", active_pack="it_service", snapshot_at=NOW),
}
# 계획 3.3 표를 이 데이터로 적은 것. 폐기·검수 대기·포인터 어긋남·ecommerce·benchmark 문서는 어디에도 없음
PUBLIC = {"T-PUB", "T-REV", "T-PUB-SAL", "T-EX"}
ALL_EMP = PUBLIC | {"T-ALL", "T-ITS"}
VISIBLE = {
    "anonymous": PUBLIC, "pending": PUBLIC, "revision": PUBLIC, "rejected": PUBLIC, "system": ALL_EMP,
    "hr": ALL_EMP | {"T-HR", "T-HR-SAL"},
    "fin_hr": ALL_EMP | {"T-HR", "T-HR-SAL", "T-FIN"},
    "admin": ALL_EMP | {"T-HR", "T-HR-SAL", "T-FIN", "T-LGL"},
}
CURRENT_CHUNKS = {  # 문서 → {현행 버전 청크 ID: (title, section_path, content)}
    d["doc_id"]: {f"{d['doc_id']}::{v['tag']}::c{i:03d}": (d["title"], f"제{i}조", text)
                  for i, text in enumerate(v["chunks"], 1)}
    for d in DOCS for v in d["versions"] if v.get("current")
}


def visible_chunks(doc_ids):
    return {cid: src for doc in doc_ids for cid, src in CURRENT_CHUNKS[doc].items()}


def cfg(**kw):
    return Config(database_url="unused", **kw)


@pytest.fixture(scope="module", autouse=True)
def _session_dictionary(test_dsn):
    """Kiwi 사용자 사전은 프로세스 전역(rag_shared.tokenize): 앞 시험이 다른 DB 개념으로 바꿔 놓았을 수 있어 세션 DB 사전을 다시 올림."""
    async def reload():
        conn = await asyncpg.connect(test_dsn)
        try:
            ontology._current = None
            await ontology.reload_if_changed(conn)
        finally:
            await conn.close()
    asyncio.run(reload())


@pytest.mark.parametrize("who", REQUESTERS)
@pytest.mark.parametrize("include_benchmark", [False, True])
def test_no_chunk_outside_acl(with_pool, who, include_benchmark):
    ctx = REQUESTERS[who]
    docs = VISIBLE[who] | ({"T-BENCH"} if include_benchmark else set())
    allowed = visible_chunks(docs)
    flt = access_filter(default_reader(ctx), active_packs(ctx, include_benchmark), TODAY, gate=Gate.READ)
    query = "출장비 정산 기준"

    async def run(pool):
        kw = await PgKeywordIndex(pool).search(flt, " ".join(tokenize_ko(query)), 100)
        vec = await PgVectorIndex(pool).search(flt, fake_vec(query), 100)
        res = await build_pg_search(pool, FakeEmbedder(), cfg(), waits=False).engine.retrieve(
            RetrievalQuery(query, include_benchmark=include_benchmark, gate=Gate.READ, tuning=tuned(candidates__results=100)), default_reader(ctx), today=TODAY)
        return kw, vec, res

    kw, vec, res = with_pool(run)
    # 키워드(토큰 OR): 볼 수 있고 토큰이 하나라도 맞는 현행 청크가 모두, 그 밖은 0건(ACTIVE 가 PUBLIC 을 보는 것 포함)
    qtok = set(tokenize_ko(query))
    assert {r.chunk_id for r in kw} == {cid for cid, src in allowed.items() if qtok & set(tokenize_ko("\n".join(src)))}
    # 벡터: 상한이 커서 볼 수 있는 현행 청크 전부, 그 밖은 0건
    assert {r.chunk_id for r in vec} == set(allowed)
    assert {c.chunk_id for c in res.chunks} <= set(allowed) and res.chunks
    assert not res.status.is_fallback


@pytest.mark.parametrize("who", REQUESTERS)
def test_related_docs_respect_acl_and_pick_best_chunk(with_pool, who):
    """확장을 켜면 개념 CON-T-001 의 대표 사규(권한 밖·폐기·다른 팩·없는 문서 포함)가 대표 청크로 후보에 들어감.
    키워드 상한을 0 으로 둬 모든 대표 사규가 대표 청크 경로를 지나게 하고, 벡터는 끔."""
    ctx = REQUESTERS[who]
    query = "여비규정 접속 코딩"  # 접속 → T-EX 제4조, 코딩 → T-PUB-SAL 제2조에만 있음
    qtok = set(tokenize_ko(query))

    def best(doc):  # 그 문서에서 토큰이 맞는 청크(이 데이터에서는 많아야 하나), 없으면 첫 청크
        chunks = CURRENT_CHUNKS[doc]
        return next((cid for cid, src in chunks.items() if qtok & set(tokenize_ko("\n".join(src)))), next(iter(chunks)))

    async def run(pool):
        tuning = tuned(expansion__mode="flat", candidates__keyword=0, candidates__results=100)
        return await build_pg_search(pool, FakeEmbedder(), cfg(vector_channel_enabled=False), waits=False).engine.retrieve(RetrievalQuery(query, gate=Gate.READ, tuning=tuning), default_reader(ctx), today=TODAY)

    res = with_pool(run)
    assert [c.concept_id for c in res.matched_concepts] == ["CON-T-001"]
    assert ("출장여비", "synonym") in [(t.token, t.source) for t in res.trace.keyword_tokens]
    assert {c.chunk_id for c in res.chunks} == {best(doc) for doc in VISIBLE[who]}  # 볼 수 있는 문서마다 하나, 그 밖은 0건
    for c in res.chunks:
        assert (c.bm25 is not None) == bool(qtok & set(c.lexemes))  # 토큰이 안 맞는 대표 청크는 bm25 None
    assert {c.chunk_id for c in res.chunks if c.bm25} == {"T-EX::v1.0::c004", "T-PUB-SAL::v1.0::c002"}  # 첫 청크가 아님


def test_narrow_scope_still_fills_top_k(with_pool):
    """권한 밖 문서(T-HR-SAL)가 더 잘 맞아도 열람 범위가 좁은 요청자의 상위 K 가 채워짐."""
    query = "연봉 밴드 기준 연봉 밴드 표"

    async def top3(pool, ctx):
        flt = access_filter(default_reader(ctx), active_packs(ctx, False), TODAY, gate=Gate.READ)
        kw = await PgKeywordIndex(pool).search(flt, " ".join(tokenize_ko(query)), 3)
        vec = await PgVectorIndex(pool).search(flt, fake_vec(query), 3)
        return [r.doc_id for r in kw], [r.doc_id for r in vec]

    async def run(pool):
        return await top3(pool, REQUESTERS["hr"]), await top3(pool, REQUESTERS["anonymous"])

    (hr_kw, hr_vec), (anon_kw, anon_vec) = with_pool(run)
    assert hr_kw == ["T-HR-SAL"] * 3 and hr_vec == ["T-HR-SAL"] * 3  # 볼 수 있으면 이 문서가 더 잘 맞음
    assert anon_kw == ["T-PUB-SAL"] * 3
    assert len(anon_vec) == 3 and set(anon_vec) <= PUBLIC


def test_tsv_roundtrip(with_pool):
    async def run(pool):
        return await pool.fetchrow("""
            SELECT count(*) AS n,
                   count(*) FILTER (WHERE to_tsvector('simple', tsv_to_text(tsv)) <> tsv) AS mismatch,
                   count(*) FILTER (WHERE tsv_to_text(tsv) = '') AS no_position
            FROM chunk""")

    r = with_pool(run)
    assert r["n"] == sum(len(v["chunks"]) for d in DOCS for v in d["versions"])  # 2.5 예문(T-EX) 포함
    assert (r["mismatch"], r["no_position"]) == (0, 0)


def test_halfvec_text_argument(with_pool):
    """'[...]' 글자 인자가 asyncpg 로 넘어가 halfvec 로 바뀜(R1-12)."""
    doc = next(d for d in DOCS if d["doc_id"] == "T-ALL")
    text = chunk_embed_text(doc, "제1조", doc["versions"][0]["chunks"][0])

    async def run(pool):
        dist = await pool.fetchval("SELECT embedding <=> $1::halfvec FROM chunk WHERE chunk_id = 'T-ALL::v1.0::c001'",
                                   str(fake_vec(text)))
        ctx = REQUESTERS["system"]
        top = await PgVectorIndex(pool).search(access_filter(default_reader(ctx), active_packs(ctx, False), TODAY, gate=Gate.READ), fake_vec(text), 1)
        return dist, top

    dist, top = with_pool(run)
    assert dist < 1e-3  # halfvec 정밀도
    assert top[0].chunk_id == "T-ALL::v1.0::c001" and 1 - top[0].distance > 0.999


def test_embedding_failure_degrades_to_keyword(with_pool):
    async def run(pool):
        eng = build_pg_search(pool, FakeEmbedder(fail=ConnectionError("down")), cfg(), waits=False).engine
        return await eng.retrieve(RetrievalQuery("출장비 정산 기준", gate=Gate.READ, tuning=TUNING), default_reader(REQUESTERS["hr"]), today=TODAY)

    res = with_pool(run)
    assert res.status.is_fallback and res.status.reason_codes == ("EMBEDDING_UNAVAILABLE",)
    assert res.chunks and all(c.cosine is None and c.bm25 is not None for c in res.chunks)
    assert {c.doc.doc_id for c in res.chunks} <= VISIBLE["hr"]


def test_dictionary_loaded_from_db(test_dsn):
    # init.sql 시드 사전(계약서 사전검토)이 DB 에서 올라와 띄어쓰기 든 용어를 붙임
    assert tokenize_ko("계약서 사전검토 요청") == ["계약서사전검토", "요청"]
    # 개념은 concept_id 순(확장 개념 수 상한이 앞에서 몇 개를 남길지 이 순서로 정함)
    ids = [c.concept_id for c in ontology.current().concepts]
    assert len(ids) > 5 and ids == sorted(ids)


# --- 3단계: 협업 그래프·그래프 채널·존재 공개 안내·검색 통계 ---
ACTIVE_DOCS = {d["doc_id"] for d in DOCS for v in d["versions"] if v.get("current") and v["status"] == "active"}
# 협업 그래프는 픽스처 edges(출처 문서별 knowledge_assertion)에서 만들어짐. 출처 문서가 볼 수 있는 현행 문서인 명제만 따라감
TITLE = {d["doc_id"]: d["title"] for d in DOCS}
OWNER = {d["doc_id"]: d["dept_owner"] for d in DOCS}  # 준비 데이터의 소관 부서(구현과 따로 적은 표)
PUBLIC_WHO = ("anonymous", "pending", "revision", "rejected")
SEES_FIN = ("fin_hr", "admin")  # T-FIN 이 출처인 명제(→ T-BADPTR·T-PENDING)까지 따라감
# (문서, is_active) — 손으로 따라간 값. 폐기(T-RETIRED)·포인터 어긋남(T-BADPTR)은 볼 수 있으면 남고 false.
# T-ECO(다른 팩)·NO-SUCH-DOC(없음)·볼 수 없는 문서·한 번도 게시되지 않은 T-PENDING 은 빠짐
PUB_NEXT = {"public": [],  # T-ALL 을 못 보므로 그 너머(T-REV · T-RETIRED)로 이어 가지 않음(25차 63줄)
            "emp": [("T-ALL", True), ("T-REV", True), ("T-RETIRED", False)],
            "fin": [("T-ALL", True), ("T-FIN", True), ("T-REV", True), ("T-BADPTR", False), ("T-RETIRED", False)]}
ALL_NEXT = {"emp": PUB_NEXT["emp"][1:], "fin": PUB_NEXT["fin"][1:]}
HR_NEXT = {"emp": PUB_NEXT["emp"], "fin": PUB_NEXT["fin"]}


def group(who):
    return "public" if who in PUBLIC_WHO else "fin" if who in SEES_FIN else "emp"


def steps(item, key):
    return [(s["doc_id"], s["is_active"]) for s in item.meta[key]]


@pytest.mark.parametrize("who", REQUESTERS)
def test_procedure_graph_drops_invisible_keeps_retired(with_pool, who):
    items = with_pool(lambda pool: build_pg_search(pool, FakeEmbedder(), cfg(), waits=False).engine.procedure_graph(
        GraphQuery(["T-PUB", "T-ALL", "T-HR"], gate=Gate.READ, hops=5), default_reader(REQUESTERS[who]), today=TODAY))
    by_src = {i.source_doc_id: i for i in items}
    if who in PUBLIC_WHO:  # 남는 단계도 충돌도 없으면 그래프가 없음
        assert items == []
        return
    assert list(by_src) == [d for d in ("T-PUB", "T-ALL", "T-HR") if d in VISIBLE[who]]  # T-HR 은 T-ALL 의 앞 단계라 그래프가 있음
    g = group(who)
    assert steps(by_src["T-PUB"], "next_steps") == PUB_NEXT[g] and by_src["T-PUB"].meta["prev_steps"] == []
    if "T-ALL" in by_src:
        assert steps(by_src["T-ALL"], "prev_steps") == [*([("T-HR", True)] if "T-HR" in VISIBLE[who] else []), ("T-PUB", True)]
        assert steps(by_src["T-ALL"], "next_steps") == ALL_NEXT[g]
    if "T-HR" in by_src:
        assert steps(by_src["T-HR"], "next_steps") == HR_NEXT[g]
    for item in items:
        assert (item.meta["workflow_name"], item.meta["current_step"]) == (
            f"{TITLE[item.source_doc_id]} 연계 절차", 2 if item.source_doc_id == "T-ALL" else 1)
        assert sorted({item.meta["current_step"], *(s["step"] for s in item.meta["prev_steps"] + item.meta["next_steps"])}) == list(
            range(1, 1 + len({item.meta["current_step"], *(s["step"] for s in item.meta["prev_steps"] + item.meta["next_steps"])})))  # 빈 번호가 없음
        for s in item.meta["prev_steps"] + item.meta["next_steps"]:  # 제목·소관 부서는 볼 수 있는 문서 행에서
            assert (s["title"], s["dept_code"], s["source_doc_id"]) == (TITLE[s["doc_id"]], OWNER[s["doc_id"]], item.source_doc_id)
            assert s.get("required_form_id") in (None, *VISIBLE[who])  # 서식은 볼 수 있는 현행 문서일 때만
        for c in item.meta["conflicts"]:  # 상대가 볼 수 있는 현행 문서일 때만. 상대의 소관 부서를 더함(qa R2)
            assert c["target_doc_id"] in VISIBLE[who] and c["target_dept_owner"] == OWNER[c["target_doc_id"]]
            assert c["target_title"] == TITLE[c["target_doc_id"]] and c["source_doc_id"] == item.source_doc_id
    forms = lambda item, key: [(s["doc_id"], s.get("required_form_id")) for s in item.meta[key]]
    if who == "system":  # 서식 T-HR 은 볼 수 없고 T-RETIRED 는 폐기라 빠짐. 폐기 문서가 출처인 명제(T-RETIRED→T-EX)는 읽지 않음
        assert forms(by_src["T-PUB"], "next_steps") == [("T-ALL", None), ("T-REV", None), ("T-RETIRED", None)]
        assert by_src["T-PUB"].meta["conflicts"] == []  # T-HR 볼 수 없음, T-PENDING 현행 아님
    if who == "hr":
        assert forms(by_src["T-PUB"], "next_steps")[0] == ("T-ALL", "T-HR")
        assert [c["target_doc_id"] for c in by_src["T-PUB"].meta["conflicts"]] == ["T-HR"]
    if who == "admin":
        assert "required_form_id" not in by_src["T-ALL"].meta["next_steps"][0]  # T-FIN 의 서식 XX-FIN-902 는 없는 문서
        assert [c["target_doc_id"] for c in by_src["T-ALL"].meta["conflicts"]] == ["T-LGL", "T-REV"]  # 폐기·검수 대기 빠짐


@pytest.mark.parametrize("who", REQUESTERS)
def test_graph_channel_adds_seed_and_only_visible_neighbors(with_pool, who):
    """셋째 목록 = 상위 문서(T-PUB) 자신, 그 뒤에 앞뒤 단계 중 볼 수 있는 현행 문서만(단계 순)."""
    res = with_pool(lambda pool: build_pg_search(pool, FakeEmbedder(), cfg(), waits=False).engine.retrieve(
        RetrievalQuery("회사 소개", strategy="graph_hybrid", gate=Gate.READ, tuning=tuned(graph__seed_documents=1, candidates__results=100)), default_reader(REQUESTERS[who]), today=TODAY))
    order = ["T-ALL", "T-ECO", "T-FIN", "T-REV", "T-BADPTR", "T-PENDING", "T-RETIRED", "NO-SUCH-DOC"]  # 단계 순(같은 단계는 ID 순)
    expected = ["T-PUB", *(d for d in order if d in VISIBLE[who] and who not in PUBLIC_WHO)]  # 비로그인 · 승인 전은 T-ALL 에서 끊김
    ranked = sorted((c for c in res.chunks if c.graph_rank), key=lambda c: c.graph_rank)
    assert [c.doc.doc_id for c in ranked] == expected and res.trace.graph_hits == len(expected)
    assert {c.chunk_id for c in res.chunks} <= set(visible_chunks(VISIBLE[who]))


@pytest.mark.parametrize("who", REQUESTERS)
def test_discoverable_hints_per_requester(with_pool, who):
    """요청자가 볼 수 없는(열람 집합과 겹치지 않는) 공개 표시·현행·활성 팩 문서만, 승인된 사용자에게만.
    hr: T-FIN 만. hr 가 볼 수 없는 T-LGL-ECO(다른 팩)·T-LGL-OLD(폐기, 포인터 NULL)·T-LGL-BAD(포인터가 archived)는
    팩·현행 조건으로 빠짐. T-ECO·T-RETIRED·T-PUB 은 ALL_EMP·PUBLIC 이라 hr 가 볼 수 있는 열람 대상이어서 애초에 대상 아님."""
    hints = with_pool(lambda pool: build_pg_search(pool, FakeEmbedder(), cfg(), waits=False).engine.discoverable_hints(
        "인사 규정 문의", default_reader(REQUESTERS[who]), today=TODAY, tuning=TUNING))
    assert [h.doc_id for h in hints] == (["T-FIN"] if who == "hr" else [])


def test_discoverable_hints_order_limit_and_fields(with_pool):
    lgl = user("ACTIVE", "LGL")
    hints = lambda pool, n: build_pg_search(pool, FakeEmbedder(), cfg(), waits=False).engine.discoverable_hints(
        "인사 규정 문의", default_reader(lgl), today=TODAY, tuning=tuned(display__hidden_notices=n))
    three, one = with_pool(lambda pool: asyncio.gather(hints(pool, 3), hints(pool, 1)))
    assert three == [DiscoverHint("T-HR", "인사 규정", "인사·노무", "HR"), DiscoverHint("T-FIN", "재무 규정", "재무·회계·세무", "FIN")]
    assert one == three[:1]  # 겹친 토큰 수(2, 1) 순
    assert [f.name for f in fields(DiscoverHint)] == ["doc_id", "title", "dept_name", "dept_owner"]  # 본문·청크 없음


def test_term_stats_match_fixture(with_pool):
    term_stats._current = None

    async def run(pool):
        await term_stats.refresh(PgKeywordIndex(pool))

    with_pool(run)
    st = term_stats.current()
    current = [src for d in ACTIVE_DOCS for src in CURRENT_CHUNKS[d].values()]  # 팩·열람과 무관한 현행 청크 전부
    df = Counter(t for src in current for t in set(tokenize_ko("\n".join(src))))
    assert st.n == len(current) == 27  # 1×10(T-LGL-ECO 포함) + T-HR-SAL 5 + T-PUB-SAL 4 + T-EX 8
    assert st.df == dict(df)


# --- 관련 법령(참고, 경계 계약 4.15): 실제 BM25·HNSW 색인과 판 고르기 ---------------------------------------------------

def test_related_laws_current_versions_one_per_law_top3_same_for_everyone(with_pool):
    async def run(pool):
        out = {}
        for who in ("anonymous", "hr", "admin"):
            res = await build_pg_search(pool, FakeEmbedder(), cfg(), waits=False).engine.retrieve(
                RetrievalQuery("출장비 정산 기준", law_min=0.21, gate=Gate.READ, tuning=TUNING), default_reader(REQUESTERS[who]), today=TODAY)
            out[who] = res
        plain = await build_pg_search(pool, FakeEmbedder(), cfg(), waits=False).engine.retrieve(RetrievalQuery("출장비 정산 기준", gate=Gate.READ, tuning=TUNING), default_reader(REQUESTERS["hr"]), today=TODAY)
        down = await build_pg_search(pool, FakeEmbedder(fail=RuntimeError("down")), cfg(), waits=False).engine.retrieve(
            RetrievalQuery("출장비 정산 기준", law_min=0.21, gate=Gate.READ, tuning=TUNING), default_reader(REQUESTERS["hr"]), today=TODAY)
        return out, plain, down

    out, plain, down = with_pool(run)
    laws = out["anonymous"].related_laws
    assert len(laws) == 3 and len({x.doc_code for x in laws}) == 3  # 법령마다 하나, 최대 3건(시행 중인 법령은 넷)
    assert {(x.doc_code, x.law_version) for x in laws} <= CURRENT_LAWS  # 시행 전·끝난 판·active 아닌 판은 없음
    assert all(out[who].related_laws == laws for who in out)  # 누구에게나 같음
    law_ids = {f"{code}::{ver}::c{i:03d}" for code, ver, *_, chunks in LAWS for i in range(1, len(chunks) + 1)}
    # 사내 결과에 안 섞임. "LAW-" 접두로 보지 않음: 실데이터에는 doc_id 가 LAW- 로 시작하는 사내 표준 양식이 있음(LAW-COMMON-016 등)
    assert all(c.chunk_id not in law_ids and c.doc.doc_id not in {code for code, *_ in LAWS} for res in out.values() for c in res.chunks)
    assert plain.related_laws == []
    assert down.status.is_fallback and len(down.related_laws) == 3  # 임베딩 장애: 키워드만으로
    assert {(x.doc_code, x.law_version) for x in down.related_laws} <= CURRENT_LAWS


def test_law_channels_see_only_versions_in_force(with_pool):
    query = " ".join(tokenize_ko("출장비 정산"))

    async def run(pool):
        laws = PgLawIndex(pool)
        kw = await laws.keyword(TODAY, query, 100)
        vec = await laws.vector(TODAY, fake_vec("출장비 정산"), 100)
        return kw, vec

    kw, vec = with_pool(run)
    want = {"LAW-T-001::v2::c001", "LAW-T-001::v2::c002", "LAW-T-005::v1::c001", "LAW-T-006::v1::c001", "LAW-T-007::v1::c001"}
    assert {r.chunk_id for r in kw} == want  # 키워드는 검색어가 든 조각만
    assert {r.chunk_id for r in vec} == want | {"LAW-T-102::v1::c001", "LAW-T-104::v1::c001"}  # 벡터는 시행 중인 조각 전부(k=100)
    assert all(r.bm25 is not None and r.law_version and r.effective_from for r in kw)


@pytest.mark.parametrize("query", ["경계표지", "경계표지 병", "경계표지 정"])
def test_law_versions_in_force_on_their_first_and_last_day(with_pool, query):
    """판 고르기의 경계(경계 계약 4.15): 오늘 시행(LAW-T-101)·오늘 종료(102)는 나오고, 내일 시행(103)·어제 종료(104)는 안 나옴.
    "병"·"정" 질의는 빠져야 할 판이 벡터로 가장 가까워, 법령 찾기의 키워드·벡터 어느 쪽이 판 조건을 빠뜨려도 결과에 들어옴."""
    bound = {"LAW-T-101", "LAW-T-102", "LAW-T-103", "LAW-T-104"}

    async def run(pool):
        laws = PgLawIndex(pool)
        kw = await laws.keyword(BOUNDARY_DAY, " ".join(tokenize_ko(query)), 100)
        vec = await laws.vector(BOUNDARY_DAY, fake_vec(query), 100)
        res = await build_pg_search(pool, FakeEmbedder(), cfg(), waits=False).engine.retrieve(
            RetrievalQuery(query, law_min=0.21, gate=Gate.READ, tuning=TUNING), default_reader(REQUESTERS["anonymous"]), today=BOUNDARY_DAY)
        return kw, vec, res

    kw, vec, res = with_pool(run)
    assert {r.doc_code for r in kw} & bound == {r.doc_code for r in vec} & bound == {"LAW-T-101", "LAW-T-102"}
    assert {x.doc_code for x in res.related_laws} & bound <= {"LAW-T-101", "LAW-T-102"}


@pytest.mark.parametrize("query, want", [("경계표지 을", "LAW-T-102::v1::c001"), ("경계표지 갑", "LAW-T-101::v1::c001")])
def test_law_channels_return_the_best_match_first(with_pool, query, want):
    """채널마다 정렬 상위 k(ORDER BY … LIMIT k). k=1 이면 가장 잘 맞는 조각 하나: 정렬이 빠지면 아무 조각이나 옴."""
    async def run(pool):
        laws = PgLawIndex(pool)
        kw = await laws.keyword(BOUNDARY_DAY, " ".join(tokenize_ko(query)), 1)
        vec = await laws.vector(BOUNDARY_DAY, fake_vec(query), 1)
        return kw, vec

    kw, vec = with_pool(run)
    assert [r.chunk_id for r in kw] == [want] and [r.chunk_id for r in vec] == [want]


@pytest.mark.parametrize("embedder", [FakeEmbedder(), FakeEmbedder(fail=RuntimeError("down"))], ids=["vector", "keyword_only"])
def test_unrelated_question_gets_no_related_laws(with_pool, embedder):
    """관련 법령 노출 하한(18차 회신 2절 2): 관련 없는 질문은 벡터 코사인이 하한 아래 · 키워드 일치도 없어 빈 목록.
    관련 있는 질문은 그대로 나옴(임베딩이 없으면 키워드 일치 법령만)."""
    async def run(pool):
        eng = build_pg_search(pool, embedder, cfg(), waits=False).engine
        far = await eng.retrieve(RetrievalQuery("회사 근처 점심 맛집 추천해 줘", law_min=0.21, gate=Gate.READ, tuning=TUNING), default_reader(REQUESTERS["hr"]), today=TODAY)
        near = await eng.retrieve(RetrievalQuery("출장비 정산 기준", law_min=0.21, gate=Gate.READ, tuning=TUNING), default_reader(REQUESTERS["hr"]), today=TODAY)
        return far, near
    far, near = with_pool(run)
    assert far.related_laws == []
    assert near.related_laws and {(x.doc_code, x.law_version) for x in near.related_laws} <= CURRENT_LAWS


@pytest.mark.parametrize("who", REQUESTERS)
def test_hierarchical_expansion_respects_acl_and_sets_vector_rank(with_pool, who):
    """P1-A hierarchical 모드는 3레인(원본·확장전용·대표사규) 병렬 검색에서도 ACL 을 100% 준수하고 vector_rank 를 기록."""
    ctx = REQUESTERS[who]
    allowed = visible_chunks(VISIBLE[who])
    query = "여비규정 접속 코딩"

    async def run(pool):
        tuning = tuned(expansion__mode="hierarchical", fusion__expansion=0.4, fusion__related_documents=0.25, candidates__results=100)
        return await build_pg_search(pool, FakeEmbedder(), cfg(), waits=False).engine.retrieve(
            RetrievalQuery(query, gate=Gate.READ, tuning=tuning), default_reader(ctx), today=TODAY
        )

    res = with_pool(run)
    assert res.chunks and {c.chunk_id for c in res.chunks} <= set(allowed)
    assert any(c.vector_rank == 1 for c in res.chunks)
    assert all(c.vector_rank is None or c.vector_rank >= 1 for c in res.chunks)
    assert ("출장여비", "synonym") in [(t.token, t.source) for t in res.trace.keyword_tokens]
