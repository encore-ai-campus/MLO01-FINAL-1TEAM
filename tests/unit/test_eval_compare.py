"""넓히기를 켠 것과 끈 것의 측정: 찾기 → 답변 → 채점 → 견줌을 가짜 엔진과 가짜 LLM 으로 끝까지."""
import asyncio
import io
import json
import sys
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import date

import pytest

import eval_compare
import eval_qa
import eval_ragas
import eval_retrieval
from rag_api.knowledge_engine import term_stats
from rag_shared.tokenize import load_dictionary
from test_eval_ragas import _cfg
from test_qa import DEPTS, QA_DEPTS, FakeEngine, chunk, result

TODAY = date(2026, 12, 26)
QUESTIONS = {"Q1": "정산 기한", "Q2": "정산 한도", "N1": "정산 없는 말"}


class Pool:
    async def fetch(self, sql):
        return []  # 법령 번호

    async def fetchval(self, sql):
        return "20000"

    @asynccontextmanager
    async def acquire(self):
        yield None

    async def close(self):
        pass


class Engine(FakeEngine):
    """Q2 만 넓히기를 켜면 넘기는 조각이 달라짐."""
    async def retrieve(self, q, who, *, today):
        await super().retrieve(q, who, today=today)
        tier2 = lambda name: replace(chunk(name, tier=2), doc=replace(chunk(name, tier=2).doc, security_level="C"))
        tier1 = lambda name: replace(chunk(name), doc=replace(chunk(name).doc, security_level="C"))
        if q.text == QUESTIONS["N1"]:
            return result([tier1("A")], cosine=0.1)
        wider = q.text == QUESTIONS["Q2"] and q.tuning.expansion.mode != "off"
        return result([tier2("S"), tier1("B" if wider else "A")])


class LLM:
    asked = 0

    def __init__(self, cfg, **kw):
        self.cfg = cfg

    async def parse(self, messages, schema, *, scope=None, transmission=None):
        LLM.asked += 1
        transmission.latency_s = 0.01
        return schema.model_validate({"status": "answered", "answer": [{"text": f"답 {LLM.asked}", "citations": ["E1"]}]})

    async def close(self):
        pass


@pytest.fixture
def folder(tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    (data / "documents.yaml").write_text(json.dumps([
        {"doc_id": d, "title": f"{d} 제목", "version_status": "active", "version_tag": "v1.0", "allowed_depts": ["ALL_EMP"], "knowledge_pack": "it_service", "security_level": "C"} for d in "ABS"]))
    case = {"mode": "qa", "actor_dept": "FIN", "category": "department_qa", "expected_doc_ids": ["A"], "expected_behavior": "answer_with_citation", "expected_answer_points": ["요점"]}
    (tmp_path / "golden.yaml").write_text(json.dumps({"cases": [
        case | {"id": "Q1", "query": QUESTIONS["Q1"]}, case | {"id": "Q2", "query": QUESTIONS["Q2"]},
        case | {"id": "N1", "query": QUESTIONS["N1"], "category": "insufficient_evidence", "expected_doc_ids": [], "expected_behavior": "insufficient_evidence", "expected_answer_points": []}]}))
    for key, value in {"RAG_DATA_DIR": str(data), "RAG_GOLDEN_QA": str(tmp_path / "golden.yaml"), "DATABASE_URL": "postgresql://fake@127.0.0.1:1/unit",
                       "LLM_PROVIDER": "compatible", "LLM_BASE_URL": "http://127.0.0.1:1/v1", "LLM_MODEL": "m"}.items():
        monkeypatch.setenv(key, value)
    load_dictionary([], "v1.0")
    monkeypatch.setattr(term_stats, "_current", term_stats.TermStats(100, {}))

    async def open_engine(cfg, **kw):
        return Pool(), Engine(result([]))

    async def load(conn, pack):
        return DEPTS, QA_DEPTS

    async def nothing_saved(path, database_url):
        return eval_retrieval.company_settings(path)

    async def no_laws(pool, today):
        return set()
    for module in (eval_retrieval, eval_qa):
        monkeypatch.setattr(module, "open_engine", open_engine)
        monkeypatch.setattr(module, "measured_settings", nothing_saved)
    monkeypatch.setattr(eval_retrieval, "laws_in_force", no_laws)
    monkeypatch.setattr(eval_retrieval.departments, "load", load)
    monkeypatch.setattr(eval_qa, "LLMClient", LLM)
    monkeypatch.setattr(LLM, "asked", 0)
    out = tmp_path / "out"
    out.mkdir()
    for mode in ("off", "flat"):
        asyncio.run(eval_retrieval.main(out / f"{mode}.retrieval.json", trace=out / f"{mode}.trace.jsonl", expansion=mode, today=TODAY))
    return out


def answer(folder, mode, repeat=None, name="answers", **more):
    file = lambda condition, kind: eval_qa.numbered(folder / f"{condition}.{kind}.jsonl", repeat)
    base = file("off", name) if mode != "off" else None
    asyncio.run(eval_qa.main(file(mode, "work"), folder / f"{mode}.qa.json", folder / f"{mode}.retrieval.json", ragas_export=file(mode, name), expansion=mode, base=base, today=TODAY, follow_up=False, **more))
    return {row["id"]: row for row in eval_compare.lines(file(mode, name))}


def test_the_whole_measurement(folder):
    judged = []

    async def judge(rec, needed):
        judged.append(rec["key"])
        return {"faithfulness": 1.0, "answer_point_coverage": len(judged) / 10, "point_hits": [True], "reasons": {"answer_point_coverage": ["까닭"]}}
    for repeat in (1, 2):
        off, flat = answer(folder, "off", repeat), answer(folder, "flat", repeat)
        assert off["Q1"]["contexts"] == ["A 본문 1", "S 본문 1"] and off["Q1"]["sent"] == ["A::v1.0::c001", "S::v1.0::c001"]  # 넘긴 순서(공식 먼저)대로 둘 다
        assert off["Q1"]["cited"] == ["A::v1.0::c001"] and off["Q1"]["security_levels"] == ["C", "C"]
        assert flat["Q1"]["reused"] and flat["Q1"]["answer_text"] == off["Q1"]["answer_text"]
        assert not flat["Q2"]["reused"] and flat["Q2"]["answer_text"] != off["Q2"]["answer_text"]
        for mode in ("off", "flat"):
            file = lambda condition, kind: eval_qa.numbered(folder / f"{condition}.{kind}.jsonl", repeat)
            asyncio.run(eval_ragas.evaluate_file(file(mode, "answers"), folder / f"{mode}.ragas.json", cache_path=file(mode, "scores"), base_cache=file("off", "scores") if mode != "off" else None,
                                                 metrics="faithfulness,answer_point_coverage", cfg=_cfg(), scorer=judge, concurrency=1))
    assert LLM.asked == 6 and judged == ["main:Q1", "main:Q2", "main:Q2"] * 2  # 되풀이마다 끔 둘, 켬은 달라진 하나

    result = eval_compare.main(folder)
    points = result["answer_point_coverage"]
    assert points["mean"] == {"off": {"n": 2, "value": 0.3}, "flat": {"n": 2, "value": 0.35}}  # 되풀이를 먼저 평균
    assert (points["against_off"]["flat"]["diff"], points["against_off"]["flat"]["better"], points["against_off"]["flat"]["worse"]) == (0.05, 1, 0)
    assert result["recall5"]["against_off"]["flat"]["diff"] == -0.5 and result["recall5"]["mean"]["off"]["n"] == 2  # 정답이 없는 문항은 찾기를 채점하지 않음
    rows = {(r["condition"], r["id"], r["repeat"]): r for r in eval_compare.lines(folder / "joined.jsonl")}
    assert len(rows) == 12
    one = rows["flat", "Q2", 2]
    assert (one["question"], one["answer"]["text"], one["reasons"]["answer_point_coverage"], one["lacking"]) == ("정산 한도", "답 6", ["까닭"], False)
    assert [(c["doc_id"], c["sent"], c["cited"], c["expected"]) for c in one["chunks"]] == [("S", 2, False, False), ("B", 1, True, False)]
    assert rows["off", "N1", 1]["answer"]["result"] == "insufficient_evidence"
    page = (folder / "questions.md").read_text(encoding="utf-8")
    assert all(text in page for text in ("정산 한도", "답 6", "까닭", "E1 · 인용"))
    assert not any(text in (folder / "compare.json").read_text(encoding="utf-8") for text in ("정산", "답"))


def test_counting_the_calls_asks_nobody(folder, capsys):
    off, flat = answer(folder, "off", name="dry", dry=True), answer(folder, "flat", name="dry", dry=True)
    planned = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith('{"condition"')]
    assert LLM.asked == 0 and not (folder / "off.work.jsonl").exists() and not (folder / "off.qa.json").exists()
    assert [(p["부를 답변"], p.get("끔의 답을 씀")) for p in planned] == [(2, None), (1, 1)] and all(p["입력 토큰 어림"] > 1000 for p in planned)
    assert off["Q1"]["result"] == "dry_run" and flat["Q1"]["reused"] and off["N1"]["result"] == "insufficient_evidence"
    assert eval_ragas.check_egress_eligibility(off["Q1"]) == (False, "not_answered")  # 세기만 한 줄은 채점하지 않음


def test_answers_made_another_way_are_not_reused(folder, monkeypatch):
    """모델이나 지시문이 다른 실행의 답을 끔의 답으로 쓰지 않음."""
    answer(folder, "off")
    monkeypatch.setenv("LLM_MODEL", "other")
    with pytest.raises(SystemExit, match="그 답을 쓸 수 없습니다"):
        answer(folder, "flat")


def test_line_separators_in_an_answer_do_not_split_the_files_read_again(folder, monkeypatch):
    """끔의 답 · 세기의 입력 · 견줌이 다시 읽는 파일에서 글의 U+2028 · U+0085 를 줄로 가르지 않음."""
    text = "첫 줄\u2028둘째 줄\x85셋째 줄"
    said = LLM.parse

    async def parse(self, *args, **kwargs):
        out = await said(self, *args, **kwargs)
        return out.model_copy(update={"answer": [out.answer[0].model_copy(update={"text": text})]})
    monkeypatch.setattr(LLM, "parse", parse)
    off, flat = answer(folder, "off"), answer(folder, "flat")
    assert flat["Q1"]["reused"] and flat["Q1"]["answer_text"] == off["Q1"]["answer_text"] == text
    cache = folder / "cache.jsonl"
    cache.write_text(json.dumps({"key": "k", "fingerprint": "f", "reasons": {"m": [text]}}, ensure_ascii=False) + "\n", encoding="utf-8")
    assert eval_ragas.read_cache(cache)["k", "f"]["reasons"] == {"m": [text]}
    asked = []
    monkeypatch.setattr(eval_ragas, "plan", lambda records, metrics: asked.extend(records) or {})  # ragas 가 없는 환경
    assert eval_ragas.plan_file(folder / "off.answers.jsonl", "faithfulness")["questions"] == 2
    assert [row["answer_text"] for row in asked] == [text, text]


def test_only_the_named_questions_are_asked(folder):
    assert answer(folder, "off", ids={"Q2"}).keys() == {"Q2"} and LLM.asked == 1
    with pytest.raises(SystemExit, match="Q9"):
        answer(folder, "off", 2, ids={"Q9"})


def test_named_questions_are_added_to_what_the_folder_already_answered(folder):
    """한 문항씩 나눠 물어도 앞의 답을 잃지 않고, 결과와 답변 파일의 문항이 같음."""
    first = answer(folder, "off", ids={"Q1"})
    assert first.keys() == {"Q1"}
    both = answer(folder, "off", ids={"Q2"})
    assert both.keys() == {"Q1", "Q2"} and both["Q1"] == first["Q1"] and LLM.asked == 2
    assert [q["id"] for q in json.loads((folder / "off.qa.json").read_text(encoding="utf-8"))["questions"]] == ["Q1", "Q2"]
    assert answer(folder, "off").keys() == set(QUESTIONS) and LLM.asked == 2  # 나머지(근거 부족)만 더함


def test_two_comparisons_are_corrected_together():
    assert eval_compare.holm([0.03, 0.02]) == [0.04, 0.04] and eval_compare.holm([0.01, 0.5]) == [0.02, 0.5] and eval_compare.holm([0.9]) == [0.9]


def test_the_paired_test_knows_a_real_gap_from_none():
    assert eval_compare.paired([0.0] * 10) == {"n": 10, "diff": 0.0, "low": 0.0, "high": 0.0, "better": 0, "worse": 0, "p": 1.0}
    gap = eval_compare.paired([0.1] * 12)
    assert gap["p"] < 0.01 and gap["low"] == gap["high"] == 0.1 and gap["better"] == 12


def test_stale_scores_excluded_on_status_change_text_change_and_missing_fingerprint(folder):
    """같은 ID라도 비응답 전환 · 답변 글 변경 · input_fingerprint 누락 시 옛 점수와 사유가 붙지 않음."""
    answer(folder, "off")
    answer(folder, "flat")

    async def judge(rec, needed):
        return {
            "faithfulness": 0.9,
            "answer_point_coverage": 0.8,
            "point_hits": [True],
            "reasons": {"faithfulness": [f"옛사유:{rec['id']}"]},
        }

    for mode in ("off", "flat"):
        asyncio.run(eval_ragas.evaluate_file(
            folder / f"{mode}.answers.jsonl",
            folder / f"{mode}.ragas.json",
            cache_path=folder / f"{mode}.scores.jsonl",
            base_cache=folder / "off.scores.jsonl" if mode != "off" else None,
            metrics="faithfulness,answer_point_coverage",
            cfg=_cfg(),
            scorer=judge,
            concurrency=1,
        ))

    # 1) off Q1: answered → insufficient_evidence 로 상태가 바뀐 경우
    # 2) off Q2: 같은 조각(sent)이지만 answer_text 가 바뀐 경우
    off_rows = eval_compare.lines(folder / "off.answers.jsonl")
    for row in off_rows:
        if row["id"] == "Q1":
            row["result"] = "insufficient_evidence"
            row["answer_text"] = "근거가 부족합니다."
        elif row["id"] == "Q2":
            row["answer_text"] = "같은 조각이지만 달라진 답변"
    (folder / "off.answers.jsonl").write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in off_rows), encoding="utf-8",
    )

    # 3) flat Q1: input_fingerprint 가 없는 옛 채점 줄
    flat_scores = eval_compare.lines(folder / "flat.scores.jsonl")
    for row in flat_scores:
        if row["id"] == "Q1":
            row.pop("input_fingerprint", None)
    (folder / "flat.scores.jsonl").write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in flat_scores), encoding="utf-8",
    )

    result = eval_compare.main(folder)
    joined = {(r["condition"], r["id"]): r for r in eval_compare.lines(folder / "joined.jsonl")}

    # off Q1(비응답 전환), off Q2(답변 글 변경), flat Q1(식별값 누락) 모두 옛 점수 · 사유가 제외됨
    for key in (("off", "Q1"), ("off", "Q2"), ("flat", "Q1")):
        assert joined[key]["scores"] == {}
        assert joined[key]["reasons"] == {}
        assert joined[key]["point_hits"] is None

    # flat Q2(정상 유지)만 점수와 사유가 연결됨
    assert joined["flat", "Q2"]["scores"] == {"faithfulness": 0.9, "answer_point_coverage": 0.8}
    assert joined["flat", "Q2"]["reasons"] == {"faithfulness": ["옛사유:Q2"]}
    assert joined["flat", "Q2"]["point_hits"] == [True]

    # compare.json 평균에 옛 점수가 섞이지 않음(off 에는 채점된 answered 가 없어 flat 만 n=1)
    assert result["faithfulness"]["mean"] == {"flat": {"n": 1, "value": 0.9}}
    assert result["answer_point_coverage"]["mean"] == {"flat": {"n": 1, "value": 0.8}}
    assert result["answer_point_coverage_or_0"]["mean"]["off"] == {"n": 1, "value": 0.0}
    page_text = (folder / "questions.md").read_text(encoding="utf-8")
    assert "옛사유:Q1" not in page_text and "옛사유:Q2" in page_text


def test_partial_rescore_merges_and_base_cache_reuse_matches_fingerprint(folder):
    """같은 입력의 일부 지표 재채점은 합쳐지고, --base-cache 재사용 줄도 정상 연결됨."""
    answer(folder, "off")
    answer(folder, "flat")

    async def judge_partial(rec, needed):
        out = {"reasons": {}}
        if "faithfulness" in needed:
            out["faithfulness"] = 0.75
            out["reasons"]["faithfulness"] = ["충실도"]
        if "answer_point_coverage" in needed:
            out["answer_point_coverage"] = 1.0
            out["point_hits"] = [True]
            out["reasons"]["answer_point_coverage"] = ["요점충족"]
        return out

    # 1단계: off 를 faithfulness 만 먼저 채점
    asyncio.run(eval_ragas.evaluate_file(
        folder / "off.answers.jsonl",
        folder / "off.ragas.json",
        cache_path=folder / "off.scores.jsonl",
        metrics="faithfulness",
        cfg=_cfg(),
        scorer=judge_partial,
        concurrency=1,
    ))
    # 2단계: 같은 off 캐시에 answer_point_coverage 만 추가 채점 (일부 지표 재채점)
    asyncio.run(eval_ragas.evaluate_file(
        folder / "off.answers.jsonl",
        folder / "off.ragas.json",
        cache_path=folder / "off.scores.jsonl",
        metrics="answer_point_coverage",
        cfg=_cfg(),
        scorer=judge_partial,
        concurrency=1,
    ))
    # 3단계: flat 은 --base-cache=off.scores.jsonl 로 Q1 재사용, Q2 신규 채점
    asyncio.run(eval_ragas.evaluate_file(
        folder / "flat.answers.jsonl",
        folder / "flat.ragas.json",
        cache_path=folder / "flat.scores.jsonl",
        base_cache=folder / "off.scores.jsonl",
        metrics="faithfulness,answer_point_coverage",
        cfg=_cfg(),
        scorer=judge_partial,
        concurrency=1,
    ))

    # 별도로 같은 (id, input_fingerprint, fingerprint)의 분리된 부분 줄도 point_hits 를 잃지 않고 합쳐짐
    off_scores_path = folder / "off.scores.jsonl"
    last_q1 = [r for r in eval_compare.lines(off_scores_path) if r["id"] == "Q1"][-1]
    extra_partial = {
        "key": "main:Q1",
        "id": "Q1",
        "fingerprint": last_q1["fingerprint"],
        "input_fingerprint": last_q1["input_fingerprint"],
        "scores": {"context_precision": 0.6},
        "reasons": {"context_precision": ["추가부분"]},
        "error": None,
    }
    with off_scores_path.open("a", encoding="utf-8") as fp:
        fp.write(json.dumps(extra_partial, ensure_ascii=False) + "\n")

    eval_compare.main(folder)
    joined = {(r["condition"], r["id"]): r for r in eval_compare.lines(folder / "joined.jsonl")}
    assert joined["off", "Q1"]["scores"] == {
        "faithfulness": 0.75, "answer_point_coverage": 1.0, "context_precision": 0.6,
    }
    assert joined["off", "Q1"]["point_hits"] == [True]
    assert joined["off", "Q1"]["reasons"] == {
        "faithfulness": ["충실도"], "answer_point_coverage": ["요점충족"], "context_precision": ["추가부분"],
    }
    # --base-cache 로 재사용된 flat Q1 도 정상 연결됨
    assert joined["flat", "Q1"]["scores"] == {"faithfulness": 0.75, "answer_point_coverage": 1.0}
    assert joined["flat", "Q1"]["point_hits"] == [True]
    assert joined["flat", "Q1"]["reasons"] == {"faithfulness": ["충실도"], "answer_point_coverage": ["요점충족"]}


def test_eval_compare_stdout_safe_under_cp949_redirection(folder, monkeypatch):
    """Windows CP949 표준 출력 리디렉션에서도 UnicodeEncodeError 없이 ASCII `-` 로 출력됨."""
    answer(folder, "off")
    answer(folder, "flat")
    buf = io.BytesIO()
    cp949_out = io.TextIOWrapper(buf, encoding="cp949", errors="strict")
    monkeypatch.setattr(sys, "stdout", cp949_out)
    eval_compare.main(folder)
    cp949_out.flush()
    printed = buf.getvalue().decode("cp949")
    assert "flat - off" in printed
    assert "\u2212" not in printed
