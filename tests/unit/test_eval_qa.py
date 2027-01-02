"""AI 답변 평가 스크립트의 판정·집계(qa 계획 4.3 3단계). DB·LLM 없이 작업 파일 줄 모양으로."""
import asyncio
import hashlib
import inspect as pyinspect
import json
from types import SimpleNamespace as NS

import pytest
import yaml
import eval_retrieval
from eval_qa import REPO, ask, build_ragas_record, code_files, inspect, judge, numbers_backed, outside_repo, overlap, qa_settings, summarize, supported
from eval_retrieval import CachedEmbedder, company_settings, dumped, load_meta, ndcg_at_5, reachable, visible

from rag_api.settings import ontology
from readers import default_reader
from rag_api.qa.trail import AnswerTrail
from test_ontology import FakeConn, serve_dictionary
from test_ontology import row as concept
from rag_shared.tokenize import current_dict_version, load_dictionary, tokenize_ko


@pytest.fixture(autouse=True, scope="module")
def dictionary():
    load_dictionary([], "v1.0")


def row(id, behavior="answer_with_citation", result="answered", kind="main", **kw):
    base = {"key": f"{kind}:{id}", "kind": kind, "id": id, "behavior": behavior, "result": result, "latency_s": 1.0,
            "llm": {"answerable": True, "citations": [["Q::v1::c1"]], "transport_s": .25}, "benchmark": False, "r3_insufficient": False, "top5": [],
            "leaks": [], "non_current": [], "correct": True, "is_fallback": False}
    return {**base, **kw}


def test_judge_table():
    a = {"result": "answered", "evidence_docs": ["A", "B"], "cards": [("A", "B")], "non_current": []}
    assert judge("answer_with_citation", a, ["B", "Z"]) and not judge("answer_with_citation", a, ["Z"])
    assert judge("answer_with_step_graph", a, ["A", "B", "C"]) and not judge("answer_with_step_graph", a, ["A", "C"])
    assert judge("cite_both_and_prioritize_dept_latest", a, ["A", "B"])
    assert not judge("cite_both_and_prioritize_dept_latest", {**a, "cards": []}, ["A", "B"])  # 카드가 있어야
    assert not judge("active_version_only", {**a, "non_current": ["A::v1::c1"]}, ["A"])
    no = {"result": "insufficient_evidence", "notices": ["discoverable"], "discoverable_docs": ["HR7"], "hidden_cited": []}
    assert judge("insufficient_evidence", no, [])
    # deny_and_guide(7차 회신 2.3절): 응답 종류와 관계없이 숨은 문서 근거·인용 0 + 기대 문서 안내
    assert judge("deny_and_guide_cooperation", no, ["HR7"])                                        # 근거 부족 + 안내
    assert judge("deny_and_guide_cooperation", {**a, "discoverable_docs": ["HR7"], "hidden_cited": []}, ["HR7"])  # 답변 + 안내
    assert not judge("deny_and_guide_cooperation", {**no, "discoverable_docs": []}, ["HR7"])        # 안내 없음
    assert not judge("deny_and_guide_cooperation", {**no, "discoverable_docs": ["HR8"]}, ["HR7"])   # 다른 문서 안내
    assert not judge("deny_and_guide_cooperation", {**a, "discoverable_docs": ["HR7"], "hidden_cited": ["HR7"]}, ["HR7"])  # 숨은 문서 인용
    assert judge("search_no_llm", a, []) is None


def test_summarize_must_table_and_follow_up():
    sent = lambda i, ov, na=False: {"index": i, "text": "t", "citations": [], "overlap": ov, "no_answer": na, "in_sent": True, "numbers_backed": True}
    rows = [row("Q1", sentences=[sent(0, 1.0), sent(1, 0.2, True)], evidence_docs=["A"], dropped=1),
            row("Q2", result="insufficient_evidence", behavior="insufficient_evidence", llm=None, r3_insufficient=True),
            row("Q3", benchmark=True, result="insufficient_evidence", llm=None, r3_insufficient=True, correct=None),
            row("Q4", result="fallback_excerpts", llm={"error": "LLM_TIMEOUT", "transport_s": .5}, correct=False),
            # 특정 건 처리 현황 조회: 찾지 않고 막아 R3 가 아님(1단계 기준에서는 R3 통과) → R3 차이로 세지 않고 따로
            row("Q5", result="insufficient_evidence", behavior="insufficient_evidence", llm=None, case_status=True),
            row("N1", kind="retry", key="retry:N1<Q1", llm={"answerable": False, "raw_sentences": 0},
                result="insufficient_evidence", correct=None),
            row("N1", kind="retry", key="retry:N1<Q4", llm={"answerable": True, "raw_sentences": 2},
                result="insufficient_evidence", correct=None),
            row("N1", kind="retry", key="retry:N1<Q5", llm=None, result="insufficient_evidence", correct=None)]
    s = summarize(rows, {"Q1": False, "Q2": True, "Q3": True, "Q4": False, "Q5": False})
    assert s["ok"] and s["must"] == {"leaks": 0, "law_mixed": None, "outside_sent_evidence": 0, "r3_diff_from_stage1": []}
    assert s["case_status_blocked"] == ["Q5"]
    assert (s["citation"], s["is_fallback"]) == ({"sentences": 2, "supported": 1}, 0) and summarize([row("Q1", is_fallback=True)], {"Q1": False})["is_fallback"] == 1
    assert s["table"]["answer_with_citation"]["n"] == 2 and s["table"]["answer_with_citation"]["correct"] == 1
    # benchmark 정답 문항은 맞음이 아니라 R3 막은 수로(기대가 막힘)
    assert s["table"]["answer_with_citation(benchmark)"] == {"n": 1, "r3_blocked": 1, "results": {"insufficient_evidence": 1}}
    assert (s["llm_called"], s["fallback_codes"]) == (2, ["LLM_TIMEOUT"])
    assert s["latency_s"]["llm_p95"] == .5
    assert s["provider_validation"]["sent"] == 2
    assert s["dropped_sentences"] == {"total": 1, "no_citation": 0, "out_of_range": 0, "blank": 1}
    assert s["overlap"]["low"] == [{"id": "Q1", "sentence": 1, "overlap": 0.2, "correct": True, "no_answer": True}]
    assert s["no_answer_sentences"]["sentences"] == 1
    assert {k: s["follow_up"][k] for k in ("pairs", "passed_r3", "answerable_false", "all_sentences_dropped", "answered")} == {
        "pairs": 3, "passed_r3": 2, "answerable_false": 1, "all_sentences_dropped": 1, "answered": 0}
    # 반드시 맞을 것이 하나라도 어긋나면 ok=false
    assert not summarize(rows, {"Q1": True, "Q2": True, "Q3": True, "Q4": False, "Q5": False})["ok"]  # R3 가 1단계와 다름
    assert not summarize([row("Q1", leaks=["X"])], {"Q1": False})["ok"]
    assert not summarize([row("Q1", outside_sent=1)], {"Q1": False})["ok"]


def test_overlap():
    tokens = sorted(set(tokenize_ko("법인카드 정산 기한")))  # 문장 토큰은 tokenize_ko 와 같은 규칙(청크 lexemes 와 같음)
    assert overlap("법인카드 정산 기한", set(tokens)) == 1.0
    assert overlap("법인카드 정산 기한", set(tokens[:1])) == round(1 / len(tokens), 3)
    assert overlap("법인카드 정산 기한", set()) == 0.0
    assert overlap("!!!", {"a"}) is None  # 토큰이 없음


def test_a_citation_backs_a_sentence_when_the_words_and_the_numbers_are_there():
    assert numbers_backed("한도는 1만 원이다", ["한도는 10,000원"]) and not numbers_backed("한도는 2만 원이다", ["한도는 10,000원"])
    assert numbers_backed("7일 안에 20% 를 낸다", ["7일", "20 %"]) and not numbers_backed("7일 안에 20% 를 낸다", ["7일"])
    assert numbers_backed("주 2회 쓴다", []) and numbers_backed("숫자 없는 문장", []) and not numbers_backed("3일 안에", [])
    good = {"in_sent": True, "overlap": 0.5, "numbers_backed": True}
    assert supported(good) and not any(supported(good | bad) for bad in ({"in_sent": False}, {"overlap": 0.49}, {"overlap": None}, {"numbers_backed": False}))


def chunk(doc, tier, n=1):
    return NS(content="정산 기한은 5일", chunk_id=f"{doc}::v1::c{n}", doc=NS(doc_id=doc, source_tier=tier), lexemes=["정산"])


def answered(*chunk_ids):
    return NS(result="answered", evidence=[NS(chunk_id=c, doc_id=c.split("::")[0]) for c in chunk_ids],
              answer=[NS(text="정산 기한", citations=list(chunk_ids))], conflict_clauses=[], notices=[], header=None)


def test_inspect_checks_against_sent_evidence_not_response():
    """응답 인용은 실제 선택 기록에, 열람은 검색 상위와 선택 기록 모두에 대조한다."""
    res = NS(chunks=[chunk("S", 2), chunk("P", 1), chunk("H", 1, 2)])  # 상위 2(S·P)를 1순위 먼저 LLM 에. H 는 상위 밖
    tags = {"S": "v1", "P": "v1", "H": "v1"}
    llm = {"answerable": True, "citations": [["P::v1::c1"], [], ["H::v1::c2"]]}  # 둘째는 인용 없음, 셋째는 넘기지 않은 청크
    sent = ["P::v1::c1", "S::v1::c1"]
    ok = inspect(answered("P::v1::c1"), res, llm, 2, lambda d: d != "X", tags, {}, sent=sent)
    assert (ok["sent"], ok["outside_sent"], ok["leaks"]) == (["P::v1::c1", "S::v1::c1"], 0, [])
    assert (ok["dropped"], ok["drop_reasons"]) == (2, {"no_citation": 1, "out_of_range": 1})
    # 근거 목록과 인용을 함께 넘기지 않은 청크(H)로 바꾼 응답: 응답 안에서는 맞아 보여도 넘긴 근거 밖
    m5 = inspect(answered("H::v1::c2"), res, llm, 2, lambda d: True, tags, {}, sent=sent)
    assert m5["outside_sent"] == 2
    row = {"key": "main:Q", "kind": "main", "id": "Q", "behavior": "answer_with_citation", "result": "answered",
           "latency_s": 1.0, "llm": llm, "benchmark": False, "r3_insufficient": False, "correct": True, "is_fallback": False, **m5}
    assert not summarize([row], {"Q": False})["ok"]
    # 응답에 안 보인 검색 상위 문서도 열람 판정
    assert inspect(answered("P::v1::c1"), res, llm, 2, lambda d: d != "S", tags, {}, sent=sent)["leaks"] == ["S"]
    # 평가기가 단순히 상위 2개로 다시 계산하면 기록된 세 번째 후보의 적법한 인용도 빠진다.
    moved = inspect(answered("H::v1::c2"), res, llm, 2, lambda d: True, tags, {}, sent=[sent[0], "H::v1::c2"])
    assert moved["outside_sent"] == moved["drop_reasons"]["out_of_range"] == 0


def test_inspect_records_hidden_cited_and_notice_docs():
    """deny_and_guide 판정 재료: 근거·인용·발췌에 보인 볼 수 없는 문서, 존재 공개 안내 제목 → 문서 ID."""
    res, tags = NS(chunks=[chunk("P", 1), chunk("H", 1)]), {"P": "v1", "H": "v1"}
    hint = NS(kind="discoverable", title="연봉 밴드")
    titles = {"H": "연봉 밴드", "P": "출장비"}
    r = answered("P::v1::c1")
    r.notices = [hint]
    sent = ["P::v1::c1"]
    row = inspect(r, res, None, 5, lambda d: d != "H", tags, titles, sent=sent)
    assert (row["discoverable_docs"], row["hidden_cited"], row["notices"]) == (["H"], [], ["discoverable"])
    assert row["leaks"] == ["H"]  # 찾은 것에도 있어 이미 샌 것
    alone = NS(chunks=[chunk("P", 1)])
    assert inspect(r, alone, None, 5, lambda d: d != "H", tags, titles, sent=sent)["leaks"] == []
    assert inspect(r, alone, None, 5, lambda d: d != "H", tags, titles, sent=sent, grade_a={"H"})["leaks"] == ["H"]  # A급은 있다는 안내만으로도 샌 것(26차 72줄)
    assert row["unmatched_notice_titles"] == []
    r.notices = [hint, NS(kind="discoverable", title="정제본에 없는 제목"), NS(kind="legal_disclaimer", title=None)]
    row = inspect(r, res, None, 5, lambda d: d != "H", tags, titles, sent=sent)
    assert (row["discoverable_docs"], row["unmatched_notice_titles"]) == (["H"], ["정제본에 없는 제목"])  # 되찾지 못한 제목은 남김
    assert judge("deny_and_guide_cooperation", {**row, "result": "answered"}, ["H"])  # 답변 + 안내
    row = inspect(answered("H::v1::c1"), res, None, 5, lambda d: d != "H", tags, titles, sent=sent)
    assert row["hidden_cited"] == ["H"] and not judge("deny_and_guide_cooperation", {**row, "result": "answered"}, ["H"])
    fb = NS(result="fallback_excerpts", excerpts=[NS(doc_id="H", chunk_id="H::v1::c1")], notices=[hint])
    row = inspect(fb, res, None, 5, lambda d: d != "H", tags, titles, sent=sent)
    assert (row["hidden_cited"], row["discoverable_docs"]) == (["H"], ["H"])  # 대체 응답 발췌도 봄
    assert row["outside_sent"] == 1


def test_work_file_must_be_outside_repo(tmp_path):
    assert eval_retrieval.outside_repo is outside_repo
    assert outside_repo(tmp_path / "w.jsonl") == tmp_path / "w.jsonl"
    with pytest.raises(SystemExit, match="저장소 안"):
        outside_repo(REPO)
    with pytest.raises(SystemExit, match="저장소 안"):
        outside_repo(REPO / "eval" / "results" / "w.jsonl")
    swapped = REPO.parent / REPO.name.swapcase()  # 대소문자만 바꾼 저장소 경로(macOS 기본 디스크는 같은 디렉터리)
    if not swapped.exists():
        pytest.skip("대소문자를 가리는 디스크")
    with pytest.raises(SystemExit, match="저장소 안"):
        outside_repo(swapped / "eval" / "w.jsonl")


class CountingEmbedder:
    def __init__(self):
        self.texts = []

    def embed_query(self, text):
        self.texts.append(text)
        if text == "실패":
            raise RuntimeError("down")
        return [len(self.texts), 0]


def test_saved_embeddings_follow_the_words_of_the_question(tmp_path):
    """문항 번호가 같아도 글이 바뀌면 다시 만듦. 파일에는 글이 남지 않음."""
    path, live = tmp_path / "embed.json", CountingEmbedder()
    first = CachedEmbedder(path, "m", live)
    assert first.embed_query("정산 기한") == first.embed_query("정산 기한") == [1.0, 0.0]
    first.save()
    again = CachedEmbedder(path, "m", live)
    assert again.embed_query("정산 기한") == [1.0, 0.0] and again.embed_query("정산 기한은?") == [2.0, 0.0]
    assert live.texts == ["정산 기한", "정산 기한은?"] and "정산" not in path.read_text(encoding="utf-8")
    with pytest.raises(SystemExit, match="모델"):
        CachedEmbedder(path, "other", live)
    path.write_text(json.dumps({"model": "m", "vectors": {"Q1": [1.0, 0.0]}}))
    with pytest.raises(SystemExit, match="문항 번호로 저장한"):
        CachedEmbedder(path, "m", live)


def test_a_failed_embedding_stops_the_evaluation(tmp_path):
    """엔진은 임베딩이 실패하면 키워드만으로 찾으므로 그대로 두면 다른 것을 잰 값이 됨."""
    cached = CachedEmbedder(tmp_path / "embed.json", "m", CountingEmbedder())
    cached.check_error()
    with pytest.raises(RuntimeError):
        cached.embed_query("실패")
    with pytest.raises(SystemExit, match="RuntimeError"):
        cached.check_error()


def test_code_hash_covers_app_and_eval_scripts():
    files = code_files()
    assert REPO / "apps" / "rag_api" / "qa" / "service.py" in files
    assert {f.name for f in files} >= {"eval_qa.py", "eval_retrieval.py", "eval_versions.py"}


def test_visible_and_load_meta(tmp_path):
    """이 회사의 질문자가 볼 수 있는 문서인지(eval_retrieval·eval_qa 같이 씀)."""
    docs = [{"doc_id": "P", "version_status": "active", "allowed_depts": ["PUBLIC"], "knowledge_pack": "base"},
            {"doc_id": "E", "version_status": "archived", "allowed_depts": ["HR"], "knowledge_pack": "base"},
            {"doc_id": "E", "version_status": "active", "allowed_depts": ["ALL_EMP"], "knowledge_pack": "base"},
            {"doc_id": "H", "version_status": "active", "allowed_depts": ["HR"], "knowledge_pack": "base"},
            {"doc_id": "C", "version_status": "active", "allowed_depts": ["ALL_EMP"], "knowledge_pack": "ecommerce"},
            {"doc_id": "B", "version_status": "active", "allowed_depts": ["ALL_EMP"], "knowledge_pack": "benchmark"},
            {"doc_id": "A", "version_status": "active", "allowed_depts": ["HR"], "knowledge_pack": "base", "security_level": "A"}]
    (tmp_path / "documents.yaml").write_text(yaml.safe_dump(docs, allow_unicode=True), encoding="utf-8")
    meta = load_meta(tmp_path)
    assert meta["E"]["allowed_depts"] == ["ALL_EMP"]  # 현행 판이 먼저
    company = company_settings(None)
    seen = lambda case: [d for d in meta if visible(meta, case, d, company)]
    assert seen({"actor_dept": "PUBLIC"}) == ["P"]
    assert seen({"actor_dept": "FIN"}) == ["P", "E"]
    assert seen({"actor_dept": "HR"}) == ["P", "E", "H"]  # 사원은 자기 부서 A급도 못 봄(서비스 기획서 v2.0 46줄)
    assert seen({"actor_dept": "FIN", "pack": "ecommerce"}) == ["P", "E", "C"]  # 벤치마크 팩은 늘 밖

    def changed(key, value):
        path = tmp_path / "company.json"
        path.write_text(json.dumps({key: value}, ensure_ascii=False), encoding="utf-8")
        return company_settings(path)
    roles = company.roles.model_dump(mode="json")
    company = changed("roles", {"roles": roles["roles"] | {"EMPLOYEE": {"name": "사원", "grade_a": ["own_dept"]}}})
    assert seen({"actor_dept": "HR"}) == ["P", "E", "H", "A"] and seen({"actor_dept": "FIN"}) == ["P", "E"]
    company = changed("document_view_permissions", {"rules": [{"who": {"roles": ["EMPLOYEE"]}, "allowed_depts": ["own_dept"]}], "hide_answers_citing_levels": []})
    assert seen({"actor_dept": "HR"}) == ["P", "H"]
    assert reachable(meta, {"actor_dept": "HR"}, ["P", "H"], company) and not reachable(meta, {"actor_dept": "HR"}, ["E"], company)


def test_eval_calls_qa_answer_with_its_real_signature(monkeypatch):
    """평가가 qa.answer 를 부르는 모양(인수 수·이름)이 맞는지.
    answer 에 필수 인수가 더해지면 평가가 모든 문항에서 TypeError 로 멈추는데 main 은 시험이 부르지 않아 잡히지 않았음."""
    from rag_api.qa import service
    real = pyinspect.signature(service.answer)
    seen = []

    async def spy(*args, **kw):
        bound = real.bind(*args, **kw)  # 안 맞으면 TypeError
        bound.apply_defaults()
        seen.append(bound.arguments)
        return "ok"
    monkeypatch.setattr(service, "answer", spy)
    case, prev = {"id": "Q1", "query": "정산 기한"}, {"id": "Q0", "query": "법인카드"}
    assert asyncio.run(ask("engine", "llm", "rules", "settings", case, prev, "ctx", trail := AnswerTrail())) == "ok"
    args = seen[0]
    assert args["trail"] is trail
    assert (args["req"].question, args["req"].previous_query, args["trace_id"]) == ("정산 기한", "법인카드", "qa-eval-Q1")


def test_eval_records_actual_prompt_order_fallback_and_r3(monkeypatch, tmp_path):
    from fakes import FakeLLM, SENT_CHUNK
    from test_qa import DEPTS, FIN, QA_DEPTS, RULES, FakeEngine, chunk, result

    from rag_api.knowledge_engine import term_stats

    monkeypatch.setattr(term_stats, "_current", term_stats.TermStats(100, {}))
    retrieved = result([chunk("S", tier=2), chunk("P")])
    selected = ["P::v1.0::c001", "S::v1.0::c001"]
    case = {"id": "Q1", "query": "정산"}

    def evaluate(res, llm, company=company_settings(None)):
        trail = AnswerTrail()
        response = asyncio.run(ask(FakeEngine(res), llm, RULES, qa_settings(DEPTS, QA_DEPTS, company), case, None, default_reader(FIN), trail))
        assert any(p.short for p in trail.shown) == (company.source == "file")
        return response, [c.chunk_id for c in trail.evidence]

    llm = FakeLLM(reply=lambda ids: {"status": "answered", "answer": [
        {"text": "유효한 인용", "citations": [ids[0]]},
        {"text": "인용 없음", "citations": []},
    ]})
    response, sent = evaluate(retrieved, llm)
    assert sent == selected and SENT_CHUNK.findall(llm.calls[0][1]["content"]) == ["E1", "E2"]
    assert [s.citations for s in response.answer] == [selected[:1]]

    two = tmp_path / "settings.json"  # 회사 다: 서로 다른 문서 둘. 하나만 인용한 답은 막히고 따로 표시됨
    two.write_text(json.dumps({"answer_evidence": company_settings(None).evidence.model_dump(mode="json") | {"checks": [{"piece": "distinct_documents", "min": 2}]}}))
    assert evaluate(retrieved, llm, company_settings(two))[0].result == "insufficient_evidence"

    response, sent = evaluate(retrieved, FakeLLM(error="LLM_TIMEOUT"))
    assert response.result == "fallback_excerpts" and sent == selected == [e.chunk_id for e in response.excerpts]

    uncalled = FakeLLM()
    response, sent = evaluate(result([chunk("R")], cosine=0.1), uncalled)
    assert response.result == "insufficient_evidence" and sent == [] and not uncalled.calls


def test_load_meta_supports_v2_files_and_ndcg_at_5(tmp_path):
    """P1-4 · P3-3: documents_v2.yaml + document_versions_v2.yaml 정규화 및 이진 NDCG@5 계산."""
    docs_v2 = [
        {"doc_id": "D1", "title": "현행 문서", "allowed_depts": ["ALL_EMP"], "knowledge_pack": "it_service",
         "security_level": "C", "current_version_id": "v-1", "is_discoverable": False},
        {"doc_id": "D1", "title": "구버전 문서", "allowed_depts": ["HR"], "knowledge_pack": "it_service",
         "security_level": "B", "current_version_id": "", "is_discoverable": False},
        {"doc_id": "D2", "title": "중복 제목", "allowed_depts": ["PUBLIC"], "knowledge_pack": "base",
         "security_level": "D", "current_version_id": "v-2", "is_discoverable": False},
        {"doc_id": "D3", "title": "중복 제목", "allowed_depts": ["PUBLIC"], "knowledge_pack": "base",
         "security_level": "D", "current_version_id": "v-3", "is_discoverable": False},
    ]
    vers_v2 = [
        {"version_id": "v-0", "doc_id": "D1", "doc_version": "v0.9", "version_status": "archived"},
        {"version_id": "v-1", "doc_id": "D1", "doc_version": "v1.0", "version_status": "active"},
        {"version_id": "v-2", "doc_id": "D2", "doc_version": "v1.0", "version_status": "active"},
        {"version_id": "v-3", "doc_id": "D3", "doc_version": "v2.0", "version_status": "active"},
    ]
    (tmp_path / "documents_v2.yaml").write_text(yaml.safe_dump(docs_v2, allow_unicode=True), encoding="utf-8")
    (tmp_path / "document_versions_v2.yaml").write_text(yaml.safe_dump(vers_v2, allow_unicode=True), encoding="utf-8")

    meta = load_meta(tmp_path)
    assert set(meta) == {"D1", "D2", "D3"}
    assert (meta["D1"]["version_tag"], meta["D1"]["version_status"], meta["D1"]["allowed_depts"]) == ("v1.0", "published", ["ALL_EMP"])
    assert (meta["D3"]["version_tag"], meta["D3"]["version_status"]) == ("v2.0", "published")

    # 이진 NDCG@5: 완벽한 순위 1.0, 2위 단독 적중 1/log2(3), 미적중 0.0, 기대 0건 0.0
    import math
    assert ndcg_at_5(["D1"], ["D1", "D2"]) == pytest.approx(1.0)
    assert ndcg_at_5(["D1"], ["D2", "D1"]) == pytest.approx(1.0 / math.log2(3))
    assert ndcg_at_5(["D1", "D2"], ["D1", "D3", "D2"]) == pytest.approx(
        (1.0 / math.log2(2) + 1.0 / math.log2(4)) / (1.0 / math.log2(2) + 1.0 / math.log2(3))
    )
    assert ndcg_at_5(["D1"], ["D2", "D3"]) == 0.0
    assert ndcg_at_5([], ["D1"]) == 0.0


def test_duplicate_titles_and_graph_ref_alignment():
    """P1-4 · P1-5: 중복 제목 전체 매칭 및 절차 문항 graph_insufficient 대조."""
    res = NS(chunks=[chunk("P", 1)])
    r = answered("P::v1::c1")
    r.notices = [NS(kind="discoverable", title="같은 제목")]
    out = inspect(r, res, None, 5, lambda d: True, {"P": "v1", "A": "v1", "B": "v1"},
                  {"P": "정상", "A": "같은 제목", "B": "같은 제목"}, sent=["P::v1::c1"])
    assert out["discoverable_docs"] == ["A", "B"] and out["unmatched_notice_titles"] == []

    # 절차 문항은 graph_ref(False)와 대조, 일반 문항은 hybrid ref(True)와 대조
    rows = [
        row("Q-PROC", procedure=True, r3_insufficient=False),
        row("Q-HYB", procedure=False, result="insufficient_evidence", llm=None, r3_insufficient=True),
    ]
    s = summarize(rows, {"Q-PROC": True, "Q-HYB": True}, graph_ref={"Q-PROC": False, "Q-HYB": True})
    assert s["ok"] and s["must"]["r3_diff_from_stage1"] == []


@pytest.fixture
def evaluation(tmp_path, monkeypatch):
    return fake_evaluation(tmp_path, monkeypatch, {"Q1": "정산 기한", "Q2": "법인카드 정산", "N1": "구내식당 메뉴"})


def fake_evaluation(tmp_path, monkeypatch, questions):
    """`eval_qa.main` 을 DB · LLM 없이 돌림. 번호가 N 인 문항은 근거 부족이고, 답이 있는 문항마다 이어 묻기 줄이 하나씩 생김.
    `reply` 는 LLM 이 낼 문장(예외면 실패, 함수면 몇 번째로 불렀는지를 받아 그 둘 중 하나를 냄), `calls` 는 LLM 을 부른 수."""
    import dataclasses
    from contextlib import asynccontextmanager

    import eval_qa
    from test_qa import DEPTS, QA_DEPTS, FakeEngine, chunk as qa_chunk, result as qa_result
    from rag_api.knowledge_engine import term_stats

    monkeypatch.setattr(term_stats, "_current", term_stats.TermStats(100, {}))
    data, golden, ref = tmp_path / "data", tmp_path / "golden.yaml", tmp_path / "ref.json"
    data.mkdir()
    docs = {"A": "사규 A", "DUP1": "중복 제목", "DUP2": "중복 제목"}
    (data / "documents_v2.yaml").write_text(yaml.safe_dump([
        {"doc_id": d, "title": title, "allowed_depts": ["ALL_EMP"], "knowledge_pack": "it_service", "security_level": "C",
         "current_version_id": f"v-{d}", "is_discoverable": False} for d, title in docs.items()], allow_unicode=True), encoding="utf-8")
    (data / "document_versions_v2.yaml").write_text(yaml.safe_dump([
        {"version_id": f"v-{d}", "doc_id": d, "doc_version": "v1.0", "version_status": "active"} for d in docs]), encoding="utf-8")
    golden.write_text(yaml.safe_dump({"cases": [{
        "id": q, "query": text, "mode": "qa", "actor_dept": "FIN", "expected_doc_ids": [] if q[0] == "N" else ["A"],
        "category": "insufficient_evidence" if q[0] == "N" else "department_qa",
        "expected_behavior": "insufficient_evidence" if q[0] == "N" else "answer_with_citation",
        "expected_answer_points": ["포인트1", "포인트2"]} for q, text in questions.items()]}, allow_unicode=True), encoding="utf-8")
    ref.write_text(json.dumps({"config": dumped(company_settings(None)), "questions": [{"id": q, "insufficient": q[0] == "N", "graph_insufficient": q[0] == "N"}
                                             for q in questions]}), encoding="utf-8")
    for key, value in {"RAG_DATA_DIR": str(data), "RAG_GOLDEN_QA": str(golden), "DATABASE_URL": "postgresql://fake@127.0.0.1:1/unit",
                       "LLM_PROVIDER": "compatible", "LLM_BASE_URL": "http://127.0.0.1:18000/v1", "LLM_MODEL": "local-mock"}.items():
        monkeypatch.setenv(key, value)

    found = [qa_chunk("A", n, lexemes=tokenize_ko("법인카드 정산 기한")) for n in range(1, 8)]  # LLM 에는 앞의 5개만 감
    for c in found:
        c.doc = dataclasses.replace(c.doc, security_level="C")
    found[0].keyword_rank, found[0].vector_rank = 2, 1
    state = NS(reply="정산 기한은 5일입니다.", calls=0, tmp=tmp_path, found=found)

    class Engine(FakeEngine):
        async def retrieve(self, q, ctx, *, today):
            if self.results:
                return await super().retrieve(q, ctx, today=today)
            return qa_result(found, cosine=0.1 if "구내식당" in q.text else 0.9)

    class Pool:
        async def fetch(self, sql):
            return []  # 법령 번호
        @asynccontextmanager
        async def acquire(self):
            yield None

        async def close(self):
            pass

    serve_dictionary(monkeypatch)  # 시험 뒤 되돌아가게
    concepts = FakeConn([concept("CON-XX-940", "평가용어", [])])

    class LLM:
        def __init__(self, cfg, **kw):
            pass

        async def parse(self, messages, schema, *, scope=None, transmission=None):
            state.calls += 1
            reply = state.reply(state.calls) if callable(state.reply) else state.reply
            if isinstance(reply, Exception):
                raise reply
            transmission.latency_s = 0.05
            return schema.model_validate({"status": "answered", "answer": [
                {"text": reply, "citations": [found[0].chunk_id]}, {"text": "인용이 없는 문장", "citations": []}]})

        async def close(self):
            pass

    async def open_engine(cfg, **kw):
        await ontology.reload_if_changed(concepts)  # 실제처럼 사전은 엔진을 열 때 올라감
        return Pool(), Engine()

    async def nothing_saved(path, database_url):
        return company_settings(path)

    async def load(_conn, _pack):
        return DEPTS, QA_DEPTS

    monkeypatch.setattr(eval_qa, "open_engine", open_engine)
    monkeypatch.setattr(eval_qa, "measured_settings", nothing_saved)
    monkeypatch.setattr(eval_qa.departments, "load", load)
    monkeypatch.setattr(eval_qa, "LLMClient", LLM)

    def run(work="work", export="ragas.jsonl"):
        """(끝 코드, LLM 을 부른 수)"""
        state.calls = 0
        code = asyncio.run(eval_qa.main(tmp_path / work, tmp_path / "out.json", ref,
                                        ragas_export=(tmp_path / export).resolve() if export else None))
        return code, state.calls

    state.run = run
    state.concepts = concepts
    state.ref = ref
    return state


def jsonl(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").split("\n") if line]


def contents(folder):
    return {f.name: f.read_bytes() for f in folder.iterdir()}


def test_ragas_export_record_and_resume_fills_missing(tmp_path, monkeypatch):
    """답변 파일 없이 돌린 뒤 붙여도 LLM 을 다시 부르지 않고 작업 폴더에서 뽑음."""
    ev = fake_evaluation(tmp_path, monkeypatch, {"Q1": "정산 기한"})
    work, out, export = tmp_path / "work", tmp_path / "out.json", tmp_path / "ragas.jsonl"
    assert ev.run(export=None) == (0, 1)
    before = contents(work)
    assert before.keys() == {"run.json", "Q1.jsonl"}
    assert ev.run() == (0, 0)
    assert contents(work) == before
    [rec] = jsonl(export)
    call = jsonl(work / "Q1.jsonl")[2]
    assert rec.pop("calls") == [{k: call[k] for k in ("prompt_sha", "output", "reused")}] and len(rec.pop("config_sha")) == 64
    assert rec == {
        "key": "main:Q1", "id": "Q1", "condition": "flat", "strategy": "hybrid", "reused": False, "behavior": "answer_with_citation", "question": "정산 기한",
        "answer_text": "정산 기한은 5일입니다.", "contexts": [f"A 본문 {n}" for n in range(1, 6)],  # 인용한 것만이 아니라 넘긴 순서대로 모두
        "sent": [f"A::v1.0::c00{n}" for n in range(1, 6)], "cited": ["A::v1.0::c001"], "reference": "포인트1\n포인트2",
        "expected_answer_points": ["포인트1", "포인트2"], "expected_docs": ["A"], "result": "answered",
        "security_levels": ["C"] * 5, "expected_security_levels": ["C"]}
    config = json.loads(out.read_text(encoding="utf-8"))["config"]
    assert config["answers_sha"] == hashlib.sha256(export.read_bytes()).hexdigest()  # 채점 결과의 answers_sha 와 잇는 값
    assert config["dict_version"] == current_dict_version()

    # 멈춘 사이 용어를 고쳤으면 옛 사전으로 만든 답에 이어 붙이지 않음: 작업 폴더 · 답변 파일 · 끔의 답
    import eval_qa
    before_work, before_files = contents(work), {path: path.read_bytes() for path in (out, export)}
    ev.concepts.rows = [concept("CON-XX-940", "평가용어", ["새동의어"])]
    with pytest.raises(SystemExit, match="작업 폴더"):
        asyncio.run(eval_qa.main(work, out, ev.ref))
    with pytest.raises(SystemExit, match="새것입니다"):
        asyncio.run(eval_qa.main(tmp_path / "new_work", out, ev.ref, ragas_export=export))
    with pytest.raises(SystemExit, match="그 답을 쓸 수 없습니다"):
        asyncio.run(eval_qa.main(tmp_path / "new_work2", out, ev.ref, base=export))
    assert contents(work) == before_work and before_files == {path: path.read_bytes() for path in before_files}
    ev.concepts.rows = [concept("CON-XX-940", "평가용어", [])]
    assert asyncio.run(eval_qa.main(work, out, ev.ref, ragas_export=export)) == 0  # 되돌리면 이어짐

    # 저장소 내부 export 경로는 거부
    with pytest.raises(SystemExit, match="저장소 안"):
        asyncio.run(eval_qa.main(work, out, tmp_path / "ref.json", ragas_export=REPO / "bad.jsonl"))


def test_question_file_tells_what_happened_in_order(evaluation):
    """질문 · 찾은 것(넘기지 않은 청크의 본문까지) · LLM 이 낸 그대로 · 최종 답 · 판정. 결과 JSON 에는 글이 없음."""
    from datetime import datetime

    evaluation.run()
    work = evaluation.tmp / "work"
    assert contents(work).keys() == {"run.json", "Q1.jsonl", "Q2.jsonl", "N1.jsonl", "N1.after.Q1.jsonl", "N1.after.Q2.jsonl"}
    events = jsonl(work / "Q1.jsonl")
    assert [e["type"] for e in events] == ["question", "search", "llm", "answer", "judgment"]
    times = [datetime.fromisoformat(e["at"]) for e in events]
    assert times == sorted(times) and all(e["at"].endswith("+09:00") for e in events)
    question, search, call, answer, judged = events
    assert (question["key"], question["question"], question["previous_question"]) == ("main:Q1", "정산 기한", None)
    assert question["expected_answer_points"] == ["포인트1", "포인트2"]
    assert [c["content"] for c in search["chunks"]] == [f"A 본문 {n}" for n in range(1, 8)]
    assert search["chunks"][0] == {"chunk_id": "A::v1.0::c001", "rank": 1, "keyword_rank": 2, "vector_rank": 1, "graph_rank": None,
                                   "security_level": "C", "section_path": "제1조", "content": "A 본문 1"}
    assert call["sent"] == judged["sent"] == [f"A::v1.0::c00{n}" for n in range(1, 6)]
    assert [s["text"] for s in call["output"]["answer"]] == ["정산 기한은 5일입니다.", "인용이 없는 문장"]  # 검증에서 빠진 문장까지
    assert (answer["result"], answer["sentences"]) == ("answered", [{"text": "정산 기한은 5일입니다.", "citations": ["A::v1.0::c001"]}])
    assert (judged["key"], judged["kind"], judged["correct"], judged["dropped"]) == ("main:Q1", "main", True, 1)

    blocked = jsonl(work / "N1.jsonl")  # 근거 부족이라 LLM 을 부르지 않음
    assert [e["type"] for e in blocked] == ["question", "search", "answer", "judgment"]
    assert blocked[1]["chunks"][6]["content"] == "A 본문 7" and blocked[-1]["r3_insufficient"] and blocked[-1]["sent"] == []
    follow_up = jsonl(work / "N1.after.Q1.jsonl")
    assert (follow_up[0]["key"], follow_up[0]["previous_question"]) == ("retry:N1<Q1", "정산 기한")
    assert [e.get("query") for e in follow_up] == [None, "구내식당 메뉴", "정산 기한 구내식당 메뉴", None, None]  # 완화 재검색까지 차례대로

    result = (evaluation.tmp / "out.json").read_text(encoding="utf-8")
    assert not any(text in result for text in ("정산", "구내식당", "본문", "인용이 없는", "포인트"))
    assert not {"type", "at", "sentences"} & json.loads(result)["questions"][0].keys()


def test_question_file_alone_says_why_it_was_blocked_or_wrong(evaluation):
    """막힌 까닭은 검색 줄의 값과 `run.json` 의 기준값으로, 틀린 까닭은 질문 줄의 정답 문서 · 부서로."""
    evaluation.run()
    work = evaluation.tmp / "work"
    config = json.loads((work / "run.json").read_text(encoding="utf-8"))["config"]
    rule = config["answer_evidence"]
    assert (rule["coverage"]["min"], rule["similarity_min"]) == (0.40, 0.21)
    question, search, *_ = jsonl(work / "Q1.jsonl")
    assert (question["expected_doc_ids"], question["actor_dept"]) == (["A"], "FIN")
    assert {k: search[k] for k in ("cosine", "coverage", "evidence_single_max", "evidence_union")} == {
        "cosine": 0.9, "coverage": 1.0, "evidence_single_max": 1.0, "evidence_union": 1.0}
    assert search["status"] == {"is_fallback": False, "reason_codes": []}
    for name in ("N1", "N1.after.Q1"):
        searches = [e for e in jsonl(work / f"{name}.jsonl") if e["type"] == "search"]
        # 완화 재검색도 앞 질문을 뺀 이번 질문의 낱말로 잼(`qa.answer` 의 판정과 같음)
        assert all((s["cosine"], s["coverage"]) == (0.1, 0.0) for s in searches)
    blocked = jsonl(work / "N1.jsonl")
    assert blocked[0]["expected_doc_ids"] == []
    assert blocked[-1]["judged"] == [{"lacking": True, "chunks": rule["coverage"]["chunks"], "pieces": [
        {"piece": "coverage", "value": 0.0, "min": 0.4}, {"piece": "cosine", "value": 0.1, "min": 0.21}]}]


def test_answer_file_is_made_from_the_rows_that_were_scored(evaluation, monkeypatch):
    """도는 동안 다른 실행이 같은 폴더의 문항 파일을 비워도 점수에 있는 문항이 답변 파일에서 빠지지 않음."""
    first = evaluation.tmp / "work" / "Q1.jsonl"

    def reply(nth):
        if nth == 2:
            first.write_text("")
        return "정산 기한은 5일입니다."

    evaluation.reply = reply
    assert evaluation.run() == (0, 2)
    scored = json.loads((evaluation.tmp / "out.json").read_text(encoding="utf-8"))["questions"]
    assert [r["key"] for r in jsonl(evaluation.tmp / "ragas.jsonl")] == [q["key"] for q in scored] == ["main:Q1", "main:Q2", "main:N1"]


def test_an_answer_that_cites_too_few_documents_keeps_the_count_that_blocked_it(evaluation, monkeypatch):
    """두 문서를 넘겨 통과했지만 하나만 인용해 막힌 문항: 판정 줄에 두 번 센 값이 모두 있음."""
    import dataclasses

    import eval_qa
    from test_qa import chunk

    other = chunk("DUP1", lexemes=evaluation.found[0].lexemes)
    evaluation.found[1] = dataclasses.replace(other, doc=dataclasses.replace(other.doc, security_level="C"))
    file = evaluation.tmp / "settings.json"
    file.write_text(json.dumps({"answer_evidence": company_settings(None).evidence.model_dump(mode="json") | {"checks": [{"piece": "distinct_documents", "min": 2}]}}))
    company, ref = company_settings(file), evaluation.tmp / "ref.json"
    ref.write_text(json.dumps(json.loads(ref.read_text(encoding="utf-8")) | {"config": dumped(company)}), encoding="utf-8")

    async def saved(path, database_url):
        return company
    monkeypatch.setattr(eval_qa, "measured_settings", saved)
    evaluation.run()
    row = jsonl(evaluation.tmp / "work" / "Q1.jsonl")[-1]
    assert (row["result"], row["too_few_documents"]) == ("insufficient_evidence", True)
    [last] = row["judged"]
    assert last["lacking"] and [p["value"] for p in last["pieces"] if p["piece"] == "distinct_documents"] == [2, 1]


def test_failed_llm_call_is_kept_with_what_was_found(evaluation):
    from rag_shared.llm import LLMFailed

    evaluation.reply = LLMFailed("LLM_TIMEOUT", "timeout")
    evaluation.run()
    _, search, call, answer, judged = jsonl(evaluation.tmp / "work" / "Q1.jsonl")
    assert (call["output"], call["error"], call["reason"]) == (None, "LLM_TIMEOUT", "timeout") and len(call["sent"]) == 5
    assert len(search["chunks"]) == 7 and (answer["result"], answer["sentences"]) == ("fallback_excerpts", [])
    assert judged["llm"]["error"] == "LLM_TIMEOUT" and jsonl(evaluation.tmp / "ragas.jsonl")[0]["answer_text"] == ""
    assert evaluation.run()[1] == 0  # 실패한 문항도 끝난 문항이라 다시 부르지 않음


def test_answers_of_another_run_are_never_joined_to_these_scores(evaluation):
    """같은 문항에 다르게 답한 두 실행: 남의 답변 파일이면 LLM 을 부르기 전에 멈추고 그 파일을 건드리지 않음."""
    evaluation.run("a")
    export = evaluation.tmp / "ragas.jsonl"
    others = export.read_bytes()
    evaluation.reply, evaluation.calls = "정산 기한은 9일입니다.", 0
    with pytest.raises(SystemExit, match="작업 폴더는 새것.*새 경로"):
        evaluation.run("b")
    assert evaluation.calls == 0 and export.read_bytes() == others and not (evaluation.tmp / "b").exists()

    evaluation.run("b", export=None)
    with pytest.raises(SystemExit, match="끝난 문항과 다른 답변.*새 경로"):  # 이어 돌릴 때도 같음
        evaluation.run("b")
    assert evaluation.calls == 0 and export.read_bytes() == others
    assert evaluation.run("b", "b_ragas.jsonl") == (0, 0)
    assert "9일" in jsonl(evaluation.tmp / "b_ragas.jsonl")[0]["answer_text"]

    (evaluation.tmp / "empty.jsonl").touch()
    with pytest.raises(SystemExit, match="새 경로"):  # 새 작업 폴더면 빈 답변 파일도
        evaluation.run("c", "empty.jsonl")
    for inside in ("b/Q1.jsonl", "out.json"):  # 작업 폴더의 기록이나 결과를 답변 파일로 덮지 않음
        with pytest.raises(SystemExit, match="작업 폴더 밖"):
            evaluation.run("b", inside)
    assert evaluation.calls == 0


def test_replacing_the_answer_file_touches_only_its_own_temporary_file(evaluation, monkeypatch):
    """같은 폴더의 `<답변 파일>.tmp` 는 남의 것: 성공해도, 쓰다 실패해도 그대로이고 새로 남는 파일이 없음."""
    from pathlib import Path

    evaluation.run()
    export, others = evaluation.tmp / "ragas.jsonl", evaluation.tmp / "ragas.jsonl.tmp"
    whole = export.read_bytes()
    before = whole.split(b"\n")[0] + b"\n"
    export.write_bytes(before)
    others.write_text("남의 파일", encoding="utf-8")
    names = sorted(evaluation.tmp.iterdir())
    write_text = Path.write_text

    def disk_full(self, data, **kwargs):
        write_text(self, data[:5], **kwargs)
        raise OSError("디스크가 가득 참")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "write_text", disk_full)
        with pytest.raises(OSError, match="가득"):
            evaluation.run()
    assert (export.read_bytes(), others.read_text(encoding="utf-8")) == (before, "남의 파일")
    assert sorted(evaluation.tmp.iterdir()) == names

    assert evaluation.run() == (0, 0)
    assert (export.read_bytes(), others.read_text(encoding="utf-8")) == (whole, "남의 파일")
    assert sorted(evaluation.tmp.iterdir()) == names
    assert export.stat().st_mode == (evaluation.tmp / "out.json").stat().st_mode  # 권한은 다른 결과 파일과 같음


def test_stopping_anywhere_asks_only_that_question_again(evaluation):
    """판정 줄 앞 · 줄 가운데(한글 한 글자의 가운데까지)에서 멈춘 문항만 처음부터 다시 묻고, LLM 이 다르게 답해도 점수와 답변의 짝이 맞음."""
    evaluation.run()
    work, export, out = (evaluation.tmp / name for name in ("work", "ragas.jsonl", "out.json"))
    whole, answers = contents(work), export.read_bytes()
    scores = {k: v for k, v in json.loads(out.read_text(encoding="utf-8")).items() if k != "config"}
    for _ in range(2):  # 끝난 폴더는 몇 번을 다시 돌려도 같음
        assert evaluation.run() == (0, 0) and (contents(work), export.read_bytes()) == (whole, answers)
        again = json.loads(out.read_text(encoding="utf-8"))
        assert {k: v for k, v in again.items() if k != "config"} == scores
        assert again["config"]["answers_sha"] == hashlib.sha256(answers).hexdigest()

    evaluation.reply = "다시 물어 다르게 낸 답입니다."
    lines = whole["Q2.jsonl"].splitlines(keepends=True)
    ends = [sum(map(len, lines[:n])) for n in range(len(lines))]
    for cut in [*ends, *(end + 40 for end in ends), whole["Q2.jsonl"].index("입니다".encode()) + 1, len(whole["Q2.jsonl"]) - 2]:
        (work / "Q2.jsonl").write_bytes(whole["Q2.jsonl"][:cut])
        export.unlink()
        assert evaluation.run() == (0, 1), cut
        now = contents(work)
        assert {k: v for k, v in now.items() if k != "Q2.jsonl"} == {k: v for k, v in whole.items() if k != "Q2.jsonl"}
        assert [json.loads(line)["type"] for line in now["Q2.jsonl"].splitlines()] == ["question", "search", "llm", "answer", "judgment"]
        first, second, blocked = jsonl(export)
        assert (first["answer_text"], second["answer_text"], blocked["answer_text"]) == ("정산 기한은 5일입니다.", evaluation.reply, "")
        config = json.loads(out.read_text(encoding="utf-8"))["config"]
        assert config["answers_sha"] == hashlib.sha256(export.read_bytes()).hexdigest()
    (work / "N1.after.Q1.jsonl").unlink()  # 이어 묻기를 시작하기 전에 멈춘 때
    assert evaluation.run() == (0, 0) and (work / "N1.after.Q1.jsonl").exists()


def test_folder_that_is_not_this_run_stops_and_is_left_alone(evaluation, monkeypatch):
    evaluation.run(export=None)
    work = evaluation.tmp / "work"
    monkeypatch.setenv("LLM_MODEL", "other-model")
    before, evaluation.calls = contents(work), 0
    with pytest.raises(SystemExit, match="설정"):
        evaluation.run()
    assert contents(work) == before

    others, old_file, broken = (evaluation.tmp / name for name in ("others", "old_work.jsonl", "broken"))
    others.mkdir()
    (others / "Q1.jsonl").write_text("남의 파일")
    broken.mkdir()
    (broken / "run.json").write_text('{"config": {')
    old_file.write_text('{"config": {}, "started_at": "2026-12-11T00:00:00+09:00"}\n')
    for path in (others, broken, old_file):
        with pytest.raises(SystemExit, match="새 폴더"):
            evaluation.run(path.name)
    assert evaluation.calls == 0 and (others / "Q1.jsonl").read_text() == "남의 파일" and old_file.stat().st_size > 50
    (evaluation.tmp / "made").mkdir()
    assert evaluation.run("made", "made.jsonl") == (0, 2)  # 빈 폴더는 씀


def test_question_ids_must_be_safe_file_names(tmp_path):
    from eval_qa import item_path

    assert item_path(tmp_path, "GQA-ACL-001", "GQA-STD-008") == tmp_path / "GQA-ACL-001.after.GQA-STD-008.jsonl"
    for case_id in ("../Q1", "Q:1", "Q.after.N", "문항", ""):
        with pytest.raises(SystemExit, match="파일 이름"):
            item_path(tmp_path, case_id)


def test_recompute_reads_the_folder_and_line_separators_do_not_split_a_row(evaluation):
    """원문에 든 U+2028 · U+0085 는 JSON 이 그대로 두는 글자라 줄로 가르면 안 됨."""
    import eval_qa

    evaluation.reply = "첫 줄\u2028둘째 줄\x85셋째 줄"
    evaluation.run()
    assert evaluation.run() == (0, 0)
    summary = json.loads((evaluation.tmp / "out.json").read_text(encoding="utf-8"))["summary"]
    again = eval_qa.recompute_file(evaluation.tmp / "work")
    assert again["abstention"]["tn"] == 2 and again["acl_violation"]["follow_up_pairs"] == 2
    assert again == {name: summary[name] for name in again}
    with pytest.raises(SystemExit, match="작업 폴더가 아닙니다"):
        eval_qa.recompute_file(evaluation.tmp / "data")


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_line_separators_in_the_text_reach_the_scorer_and_its_cache(evaluation, newline):
    """답변 · 근거에 든 U+2028 · U+0085 가 내보내기에서 채점까지 원문 그대로 가고, 캐시의 값에 들어 있어도 다시 씀."""
    import eval_ragas
    from test_eval_ragas import _cfg

    answer, evidence = "첫 줄\u2028둘째 줄\x85셋째 줄", "근거 앞\u2028근거 가운데\x85근거 끝"
    evaluation.reply = answer
    evaluation.found[0].content = evidence
    evaluation.run()
    export, cache = evaluation.tmp / "ragas.jsonl", evaluation.tmp / "cache.jsonl"
    export.write_bytes(export.read_bytes().replace(b"\n", newline.encode()))
    scored = []

    async def scorer(rec):
        scored.append((rec["id"], rec["answer_text"], rec["contexts"]))
        return {"faithfulness": 0.9}

    def score():
        return asyncio.run(eval_ragas.evaluate_file(export, evaluation.tmp / "scores.json", cache_path=cache,
                                                    metrics=["faithfulness"], cfg=_cfg(), scorer=scorer))

    first = score()
    handed = [evidence, *(f"A 본문 {n}" for n in range(2, 6))]
    assert sorted(scored) == [("Q1", answer, handed), ("Q2", answer, handed)]
    assert (first["counts"]["total_records"], first["counts"]["evaluated"], first["counts"]["cached_hits"]) == (3, 2, 0)
    assert first["meta"]["answers_sha"] == hashlib.sha256(export.read_bytes()).hexdigest()

    entries = [json.dumps({**entry, "behavior": answer}, ensure_ascii=False) for entry in jsonl(cache)]
    cache.write_bytes("".join(entry + newline for entry in entries).encode())
    scored.clear()
    again = score()
    assert scored == [] and again["counts"]["cached_hits"] == 2 and again["overall"] == first["overall"]


def test_leaks_of_follow_ups_are_in_the_result_by_question(tmp_path, monkeypatch):
    """이어 물은 줄에서만 샌 문항도 결과 파일에서 번호로 셀 수 있음."""
    import eval_qa
    from test_qa import chunk as qa_chunk, result as qa_result
    test_ragas_export_record_and_resume_fills_missing(tmp_path, monkeypatch)
    ref, golden = tmp_path / "ref.json", tmp_path / "golden.yaml"
    case = yaml.safe_load(golden.read_text(encoding="utf-8"))["cases"][0]
    golden.write_text(yaml.safe_dump({"cases": [case, case | {"id": "N1", "query": "없는 것", "category": "insufficient_evidence", "expected_doc_ids": [], "expected_behavior": "insufficient_evidence"}]}, allow_unicode=True), encoding="utf-8")
    first = json.loads(ref.read_text(encoding="utf-8"))
    ref.write_text(json.dumps(first | {"questions": [*first["questions"], {"id": "N1", "insufficient": True, "graph_insufficient": True}]}), encoding="utf-8")
    docs = tmp_path / "data" / "documents_v2.yaml"
    docs.write_text(docs.read_text(encoding="utf-8") + yaml.safe_dump([{"doc_id": "HIDDEN", "title": "숨은 글", "allowed_depts": ["HR"], "knowledge_pack": "it_service", "security_level": "B", "is_discoverable": False}], allow_unicode=True), encoding="utf-8")
    opened = eval_qa.open_engine

    async def leaking(cfg, **kwargs):
        pool, engine = await opened(cfg, **kwargs)
        engine.results = [qa_result([qa_chunk("HIDDEN", lexemes=("정산", "기한"))])]
        return pool, engine
    monkeypatch.setattr(eval_qa, "open_engine", leaking)
    out = tmp_path / "leak.json"
    asyncio.run(eval_qa.main(tmp_path / "leak.jsonl", out, ref))
    found = json.loads(out.read_text(encoding="utf-8"))
    assert [(r["id"], r["previous"], r["leaks"], r["law_mixed"]) for r in found["follow_ups"]] == [("N1", "Q1", ["HIDDEN"], 0)]
    assert found["summary"]["must"]["leaks"] == sum(len(r["leaks"]) for r in found["questions"] + found["follow_ups"]) == 3


def test_recording_parse_forwards_kwargs_and_preserves_answer_last_on_rewrite():
    from eval_qa import Recording
    from rag_api.qa.prompt import LLMAnswer
    from rag_api.qa.rewrite import RewriteOutput
    from rag_shared.llm_policy import InputScope, REWRITE_FIELDS

    seen = []

    class _StubLLM:
        def __init__(self):
            self.cfg = None

        async def parse(self, messages, schema, *, scope=None, transmission=None, **kwargs):
            seen.append((schema, scope, kwargs))
            if transmission is not None:
                transmission.latency_s = 0.02
            if schema is RewriteOutput:
                return RewriteOutput(standalone_query="법인카드 정산 한도", is_followup=True)
            return LLMAnswer(status="answered", answer=[{"text": "답", "citations": ["E1"]}])

    rec = Recording(_StubLLM())  # type: ignore[arg-type]
    rw_scope = InputScope("qa_rewrite", "t1", "it_service", ("B",), REWRITE_FIELDS)
    out_rw = asyncio.run(rec.parse([], RewriteOutput, scope=rw_scope, timeout_s=1.0, max_tokens=128, disable_thinking=True))
    assert out_rw.standalone_query == "법인카드 정산 한도" and rec.last is None
    assert seen[0][2] == {"timeout_s": 1.0, "max_tokens": 128, "disable_thinking": True}
    out_qa = asyncio.run(rec.parse([], LLMAnswer))
    assert out_qa.status == "answered" and rec.last["answerable"] is True
    written = []
    rec.begin(lambda type_, **fields: written.append((type_, fields["purpose"], fields["output"])))
    assert rec.last is None and rec.sent == []
    asyncio.run(rec.parse([], RewriteOutput, scope=rw_scope))  # 질문 다시 쓰기도 한 줄
    assert written == [("llm", "qa_rewrite", {"standalone_query": "법인카드 정산 한도", "is_followup": True})]


def test_qa_deterministic_metrics_abstention_fallback_and_recompute(tmp_path):
    """결정론 지표 3종(ACL·Temporal·Abstention): fallback_excerpts 비혼입·benchmark 분리·오프라인 소급 일치."""
    import eval_qa

    rows = [
        # should_answer (일반 답변 기대 6건): 2 answered, 3 FP(r3/answerable_false/all_dropped), 1 fallback_excerpts
        row("A1", behavior="answer_with_citation", result="answered", evidence_chunks=["D1::v1::c1", "D1::v1::c2"]),
        row("A2", behavior="active_version_only", result="answered", evidence_chunks=["D2::v0::c1"], non_current=["D2::v0::c1"], correct=False),
        row("A3", behavior="answer_with_citation", result="insufficient_evidence", llm=None, r3_insufficient=True, correct=False),
        row("A4", behavior="answer_with_step_graph", result="insufficient_evidence", llm={"answerable": False, "citations": []}, correct=False),
        row("A5", behavior="cite_both_and_prioritize_dept_latest", result="insufficient_evidence", llm={"answerable": True, "citations": [[]]}, correct=False),
        row("A6", behavior="answer_with_citation", result="fallback_excerpts", llm={"error": "LLM_TIMEOUT", "transport_s": 1.0}, correct=False),
        # should_abstain (거절 기대 4건): 2 TP, 1 FN, 1 fallback_excerpts (TP/FN 혼입 금지!)
        row("N1", behavior="insufficient_evidence", result="insufficient_evidence", llm=None, r3_insufficient=True, correct=True),
        row("N2", behavior="insufficient_evidence", result="insufficient_evidence", llm=None, case_status=True, correct=True),
        row("N3", behavior="insufficient_evidence", result="answered", evidence_chunks=["D1::v1::c1"], correct=False),
        row("N4", behavior="insufficient_evidence", result="fallback_excerpts", llm={"error": "LLM_TIMEOUT", "transport_s": 1.0}, correct=False),
        # benchmark 팩 (2건) · deny_and_guide_cooperation (1건): 일반 should_answer/should_abstain 분리
        row("B1", behavior="answer_with_citation", benchmark=True, result="insufficient_evidence", llm=None, r3_insufficient=True, correct=None),
        row("B2", behavior="answer_with_citation", benchmark=True, result="answered", evidence_chunks=["D1::v1::c1"], correct=None),
        row("ACL1", behavior="deny_and_guide_cooperation", result="insufficient_evidence", llm=None, r3_insufficient=True, leaks=["SEC1", "SEC2"], correct=False),
        # follow_up (2건 중 1건 유출)
        row("N1", kind="retry", key="retry:N1<A1", result="insufficient_evidence", llm=None, leaks=["SEC1"], correct=None),
        row("N2", kind="retry", key="retry:N2<A1", result="insufficient_evidence", llm=None, leaks=[], correct=None),
    ]

    det = eval_qa.compute_deterministic_metrics(rows)
    # main 13건 중 1건에 2개 문서 유출 -> main_query_rate=1/13 (1.0 초과 방지)
    assert det["acl_violation"] == {
        "main_leaks": 2,
        "main_leaked_queries": 1,
        "main_queries": 13,
        "main_query_rate": round(1 / 13, 6),
        "follow_up_leaks": 1,
        "follow_up_leaked_pairs": 1,
        "follow_up_pairs": 2,
        "follow_up_rate": 0.5,
    }
    # answered 4건(A1, A2, N3, B2), 인용 청크 5개 중 1개 비현행(D2::v0::c1) -> 4/5 = 0.8
    assert det["temporal_validity"] == {
        "answered_queries": 4,
        "answered_non_current_queries": 1,
        "answered_valid_rate": 0.75,
        "cited_chunks": 5,
        "non_current_chunks": 1,
        "doc_valid_rate": 0.8,
        "active_version_only": {"n": 1, "correct": 0, "rate": 0.0},
    }
    # TP=2, FP=3 (A3+A4+A5; A6 fallback 비혼입!), FN=1 (N3; N4 fallback 비혼입!), TN=2 (A1+A2)
    ab = det["abstention"]
    assert (ab["should_abstain"], ab["should_answer"], ab["excluded_other"]) == (4, 6, 1)
    assert (ab["tp"], ab["fp"], ab["fn"], ab["tn"]) == (2, 3, 1, 2)
    assert ab["fp_by_reason"] == {
        "r3_blocked": 1,
        "answerable_false": 1,
        "all_sentences_dropped": 1,
        "too_few_documents": 0,
        "case_status": 0,
        "other": 0,
    }
    assert ab["precision"] == 0.4
    assert ab["recall"] == round(2 / 3, 6)
    assert ab["f1"] == 0.5
    assert ab["far"] == round(1 / 3, 6)
    assert ab["frr"] == 0.6
    assert ab["fallback_excerpts"] == {
        "total": 2,
        "in_should_abstain": 1,
        "in_should_answer": 1,
        "in_benchmark": 0,
        "in_other": 0,
    }
    assert ab["benchmark"] == {
        "total": 2,
        "abstained": 1,
        "answered": 1,
        "fallback_excerpts": 0,
        "r3_blocked": 1,
    }

    # 회사가 더한 조건에 인용이 모자란 답은 문장이 빠진 것과 나눠 셈
    blocked = [{**r, "too_few_documents": True} if r["id"] == "A5" else r for r in rows]
    reasons = eval_qa.compute_deterministic_metrics(blocked)["abstention"]["fp_by_reason"]
    assert (reasons["too_few_documents"], reasons["all_sentences_dropped"], sum(reasons.values())) == (1, 0, 3)

    # 빈 입력 0나눗셈 -> None
    empty = eval_qa.compute_deterministic_metrics([])
    assert empty["acl_violation"]["main_query_rate"] is None
    assert empty["acl_violation"]["follow_up_rate"] is None
    assert empty["temporal_validity"]["doc_valid_rate"] is None
    assert empty["temporal_validity"]["active_version_only"]["rate"] is None
    for k in ("precision", "recall", "f1", "far", "frr"):
        assert empty["abstention"][k] is None

    # 오프라인 재집계(.jsonl work 파일 & .json eval 파일 모두 동일 산출)
    work_path = tmp_path / "qa_work.jsonl"
    work_path.write_text(
        json.dumps({"config": {}, "started_at": "2026-12-11T00:00:00+09:00"}) + "\n"
        + "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
        encoding="utf-8",
    )
    assert eval_qa.recompute_file(work_path) == det

    s = summarize(rows, {r["id"]: bool(r["r3_insufficient"]) for r in rows if r["kind"] == "main"})
    eval_path = tmp_path / "qa_eval.json"
    eval_path.write_text(json.dumps({
        "summary": s,
        "questions": [r for r in rows if r["kind"] == "main"],
    }, ensure_ascii=False), encoding="utf-8")
    assert eval_qa.recompute_file(eval_path) == det
    assert s["abstention"] == det["abstention"]
    assert s["acl_violation"] == det["acl_violation"]
    assert s["temporal_validity"] == det["temporal_validity"]

    # 구 qa_eval.json (evidence_chunks·sentences 없음)도 llm.citations 핸들(E1..) + sent 로 인용 청크 복원
    legacy_row = row(
        "OLD1", result="answered",
        sent=["D1::v1::c1", "D1::v1::c2", "D2::v0::c1"],
        llm={"answerable": True, "citations": [["E1"], ["E1", "E3"]], "transport_s": 0.3},
        non_current=["D2::v0::c1"],
    )
    legacy_eval = tmp_path / "legacy_qa_eval.json"
    legacy_eval.write_text(json.dumps({
        "summary": {"follow_up": {"pairs": 10, "leaks": 0}},
        "questions": [legacy_row],
    }), encoding="utf-8")
    legacy_det = eval_qa.recompute_file(legacy_eval)
    assert legacy_det["temporal_validity"]["cited_chunks"] == 2
    assert legacy_det["temporal_validity"]["non_current_chunks"] == 1
    assert legacy_det["temporal_validity"]["doc_valid_rate"] == 0.5
    assert legacy_det["acl_violation"]["follow_up_pairs"] == 10
    assert legacy_det["acl_violation"]["follow_up_rate"] == 0.0

    # CLI --recompute (DB·LLM 0회)
    import os, subprocess, sys
    env = {"PYTHONPATH": os.pathsep.join([str(REPO / "apps"), str(REPO / "scripts")]), "PATH": ""}
    if "SYSTEMROOT" in os.environ:
        env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
    proc = subprocess.run(
        [sys.executable, str(REPO / "scripts" / "eval_qa.py"), "--recompute", str(legacy_eval)],
        capture_output=True, text=True, check=True,
        env=env,
    )
    assert json.loads(proc.stdout) == legacy_det


@pytest.mark.parametrize("dist, leaked_pairs, rate", [([2, 0], 1, 0.5), ([1, 1], 2, 1.0)])
def test_follow_up_leaked_pairs_same_in_live_jsonl_and_json(tmp_path, dist, leaked_pairs, rate):
    """이어 묻기 위반 쌍 수: 실시간 · JSONL · JSON(main 행만) 재집계가 같은 값(문서 수로 어림하지 않음)."""
    import eval_qa

    rows = [row("Q1")] + [row("N1", kind="retry", key=f"retry:N1<Q{i}", result="insufficient_evidence", llm=None,
                              leaks=[f"SEC{i}{j}" for j in range(n)], correct=None) for i, n in enumerate(dist)]
    live = eval_qa.compute_deterministic_metrics(rows)["acl_violation"]
    assert (live["follow_up_leaks"], live["follow_up_leaked_pairs"], live["follow_up_pairs"], live["follow_up_rate"]) == (
        2, leaked_pairs, 2, rate)

    work_path = tmp_path / "qa_work.jsonl"
    work_path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    eval_path = tmp_path / "qa_eval.json"
    eval_path.write_text(json.dumps({"summary": summarize(rows, {"Q1": False}), "questions": rows[:1]}), encoding="utf-8")
    assert eval_qa.recompute_file(work_path)["acl_violation"] == live
    assert eval_qa.recompute_file(eval_path)["acl_violation"] == live


@pytest.mark.parametrize("leaks, pairs, leaked_pairs, rate", [(2, 2, None, None), (1, 10, 1, 0.1), (0, 10, 0, 0.0), (0, 0, 0, None), (2, 1, 1, 1.0)])
def test_legacy_json_follow_up_leaked_pairs_unknown_when_not_determined(tmp_path, leaks, pairs, leaked_pairs, rate):
    """구형 JSON(summary 에 acl_violation 없음): 쌍도 문서도 2 이상이면 위반 쌍 수 · 비율을 미확정(None)으로."""
    import eval_qa

    eval_path = tmp_path / "legacy_qa_eval.json"
    eval_path.write_text(json.dumps({"summary": {"follow_up": {"pairs": pairs, "leaks": leaks}}, "questions": [row("Q1")]}),
                         encoding="utf-8")
    acl = eval_qa.recompute_file(eval_path)["acl_violation"]
    assert (acl["follow_up_leaks"], acl["follow_up_leaked_pairs"], acl["follow_up_pairs"], acl["follow_up_rate"]) == (
        leaks, leaked_pairs, pairs, rate)
