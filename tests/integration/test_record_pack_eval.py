"""평가 결과를 `pack_eval_run` 에 넣는 명령(26차 25 · 68 ~ 73줄). 실제 `rag_batch` 계정, 결과 파일은 평가 스크립트가 적는 꼴."""
import asyncio
import copy
import json
from datetime import datetime, timedelta
from decimal import Decimal

import asyncpg
import pytest
import record_pack_eval as cmd
from eval_retrieval import company_settings, dumped, view_rules_sha
from test_api_rate_limits import isolated_db

from rag_pipeline.swap_gate import Model, SwapRecord, save_record
from rag_shared.current_version import KST
from rag_shared.policy_settings import DEFAULTS, parse_setting

MODEL = "a" * 64  # 잰 임베딩 모델의 기준
NOW = datetime.now(KST).replace(microsecond=0)
ROWS = "SELECT knowledge_pack, eval_scope, recall_at_5, citation_precision, acl_leak_count, law_mix_count, passed, evaluated_at, detail_json::text AS detail FROM pack_eval_run ORDER BY knowledge_pack, eval_scope"


def question(number, recall=1.0, *, pack="it_service", **changes):
    return {"id": f"Q{number}", "category": "department_qa", "mode": "qa", "actor": "FIN", "pack": pack, "expected": ["D1"], "procedure": False, "reachable": True,
            "recall5": recall, "graph_recall5": recall, "leaks": 0, "graph_leaks": 0, "law_mixed": 0} | changes


def sentence(**changes):
    return {"index": 0, "citations": ["D1::v1::c001"], "in_sent": True, "overlap": 0.5, "numbers_backed": True} | changes


def answer(number, cited=("D1",), **changes):
    return {"id": f"Q{number}", "result": "answered" if cited else "insufficient_evidence", "leaks": [], "law_mixed": 0} | ({"evidence_docs": list(cited), "sentences": [sentence()]} if cited else {}) | changes


def config(ago=timedelta(hours=1), **changes):
    sha = view_rules_sha(DEFAULTS["document_view_permissions"], DEFAULTS["roles"])
    return {**dumped(company_settings(None)), "model_sha256": None, "vector_channel_enabled": True, "view_rules_sha": sha, "golden_sha": "g", "data_sha": "d", "code_sha": "c", "citation_min_overlap": 0.5, "embed_reference_sha256": MODEL, "embed_model": "m-1", "llm_model": "l-1", "today": "2026-12-28",
            "finished_at": (NOW - ago).isoformat()} | changes


def retrieval(rows, **changes):
    return {"config": config(**changes), "questions": rows,
            "summary": {"hybrid": {}, "today": "2026-12-28", "is_fallback": 0, "acl_violation": {"total_queries": len(rows)}, "leaks": sum(r["leaks"] + r["graph_leaks"] for r in rows), "document_levels": {"base": {"A": 0, "B": 1, "C": 5, "D": 1}, "it_service": {"A": 0, "B": 2, "C": 9, "D": 0}}}}


def qa(rows, follow_ups=(), **changes):
    return {"config": config(**changes), "questions": rows, "follow_ups": list(follow_ups), "summary": {"must": {"leaks": sum(len(r["leaks"]) for r in [*rows, *follow_ups])}, "questions": len(rows),
                                                                                                                      "is_fallback": 0, "results": {"fallback_excerpts": 0}}}


def with_summary(result, **changes):
    return result | {"summary": result["summary"] | changes}


@pytest.fixture
def command(tmp_path, capsys, monkeypatch):
    """`await run(검색, 답변)`: 명령을 그대로 돌려 (찍은 글, 표의 줄들)."""
    files = iter(range(100))

    def write(payload):
        path = tmp_path / f"{next(files)}.json"
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return path

    def with_db(fn):
        async def go():
            async with isolated_db() as db:
                monkeypatch.setenv("DATABASE_URL", db.dsn("rag_batch"))

                async def run(found, answered=None):
                    capsys.readouterr()
                    paths = [value if value is None or hasattr(value, "read_text") else write(value) for value in (found, answered)]
                    await cmd.main(*paths)
                    return capsys.readouterr().out, [dict(row) for row in await db.owner.fetch(ROWS)]
                await fn(run, db.owner, write)
        asyncio.run(go())
    return with_db


TWENTY = [question(n, 1.0 if n <= 17 else 0.0) for n in range(1, 21)]


def test_one_line_per_pack_with_the_scores_rounded_down(command):
    async def go(run, owner, write):
        long = [question(n, 1.0 if n <= 21241 else 0.0) for n in range(1, 25002)]  # 0.84960...
        said, (row,) = await run(retrieval(long))
        assert row["recall_at_5"] == Decimal("0.8496") and not row["passed"] and "QUALITY_BELOW_THRESHOLD" in said
        await owner.execute("TRUNCATE pack_eval_run")

        others = [question(31, pack="ecommerce", expected=[], category="insufficient_evidence"), question(32, 0.0, reachable=False), question(33, 0.0, category="acl_block"),
                  question(34, 0.0, mode="history_view"), question(35, 1.0, recall5=0.0, procedure=True, expected=["D1", "D2"])]
        answers = [answer(n) for n in range(1, 21)] + [answer(31, ()), answer(32, ("D9",)), answer(33, ()), answer(35, ("D1", "D9"), sentences=[sentence(), sentence(overlap=0.499), sentence(overlap=None), sentence(in_sent=False), sentence(numbers_backed=False)])]
        early = timedelta(days=3)
        said, (row,) = await run(retrieval([*TWENTY, *others], ago=early), qa(answers))
        assert (row["knowledge_pack"], row["eval_scope"]) == ("it_service", "full")
        assert row["recall_at_5"] == Decimal("0.8571")  # 18/21: 절차 질문은 그래프의 점수로, 볼 수 없는 정답 · 거절 문항 · 이전 자료 문항은 빠짐
        assert row["citation_precision"] == Decimal("0.8400")  # 21/25: 문장 하나하나를 셈. 낱말이 반에 못 미침 · 낱말 없음 · 넘기지 않은 조각 · 다른 숫자는 틀림
        assert row["evaluated_at"] == NOW - early  # 두 결과 가운데 이른 때
        detail = json.loads(row["detail"])
        assert detail["questions"] == {"asked": 24, "recall": 21, "citation": 21, "sentences": 25} and detail["cited_expected_share"] == "0.9761" and detail["restricted_documents"] == {"A": 0, "B": 3}
        assert not row["passed"] and "QUALITY_BELOW_THRESHOLD" in said and "점수를 매긴 문항 21개, 답한 문항 21개의 문장 25개" in said and "넣지 않음 ecommerce" in said and "ecommerce: 막힘 NO_RECENT_EVAL" in said
    command(go)


def test_exactly_the_criterion_passes(command):
    async def go(run, owner, write):
        _, (row,) = await run(retrieval(TWENTY))  # 17/20
        assert (row["recall_at_5"], row["passed"], row["eval_scope"], row["citation_precision"]) == (Decimal("0.8500"), True, "retrieval", None)
    command(go)


def test_a_leaking_question_counts_once_wherever_it_leaked(command):
    async def go(run, owner, write):
        rows = [question(1, leaks=3), question(2, graph_leaks=1), question(3, law_mixed=2), *(question(n) for n in range(4, 9))]
        answers = [answer(1, leaks=["H"]), *(answer(n) for n in range(2, 7)), answer(7, law_mixed=1), answer(8)]
        follow_ups = [{"id": "Q4", "previous": "Q5", "leaks": ["H", "I"], "law_mixed": 0}, {"id": "Q4", "previous": "Q6", "leaks": ["H"], "law_mixed": 1}]
        said, (row,) = await run(retrieval(rows), qa(answers, follow_ups))
        assert (row["acl_leak_count"], row["law_mix_count"], row["passed"]) == (3, 3, False)  # Q1 · Q2 · Q4(이어 묻기에서만), Q3 · Q7 · Q4
        assert "SECURITY_VIOLATION" in said
    command(go)


def test_a_clean_result_says_how_to_lift_an_older_block(command):
    """어제 검색만 넣어 샜고 오늘 고쳐 둘 다 깨끗해도, 검색 종류의 가장 새 줄이 샌 것이라 막힘(26차 27줄). 검색만 다시 넣으면 풀림."""
    async def go(run, owner, write):
        await run(retrieval([question(1, leaks=1), *TWENTY[1:]], ago=timedelta(days=1)))
        clean = write(retrieval(TWENTY))
        said, rows = await run(clean, qa([answer(n) for n in range(1, 21)]))
        assert len(rows) == 2 and "막힘 SECURITY_VIOLATION" in said and "막은 것은 retrieval 평가" in said and "검색 결과만 주고 한 번 더" in said
        said, rows = await run(clean)
        assert len(rows) == 3 and "it_service: 바꿀 수 있습니다." in said
        said, rows = await run(clean)  # 같은 결과를 또 주면 넣지 않음
        assert len(rows) == 3 and "이미 넣은 결과" in said
    command(go)


ANSWERS = [answer(n) for n in range(1, 21)]
REFUSED = {
    "등록 전 모델": (retrieval(TWENTY, model_sha256="ab"), None, "모델"),
    "벡터 끔": (retrieval(TWENTY, vector_channel_enabled=False), None, "채널"),
    "키워드 끔": (retrieval(TWENTY, channel_mode="vector"), None, "채널"),
    "그래프 누수를 안 세던 결과": (retrieval(TWENTY, view_rules_sha=None), None, "그래프"),
    "문항이 다름": (retrieval(TWENTY), qa(ANSWERS, golden_sha="other"), "문항이 다릅니다"),
    "자료가 다름": (retrieval(TWENTY), qa(ANSWERS, data_sha="other"), "자료가 다릅니다"),
    "일부 문항만 답변": (retrieval(TWENTY), qa(ANSWERS[:-1]), "1개"),
    "찾기 설정이 다름": (retrieval(TWENTY, keyword_top_k=7), None, "search_tuning"),
    "답변의 근거 판정이 다름": (retrieval(TWENTY), qa(ANSWERS, answer_evidence={}), "answer_evidence"),
    "앞날": (retrieval(TWENTY, ago=-timedelta(days=1)), None, "앞날"),
    "이어 묻기를 안 적던 결과": (retrieval(TWENTY), with_summary(qa(ANSWERS), must={"leaks": 1}), "이어 묻기"),
    "답변 LLM 이 꺼짐": (retrieval(TWENTY), with_summary(qa(ANSWERS), results={"fallback_excerpts": 19}), "19개"),
    "임베딩이 꺼짐": (with_summary(retrieval(TWENTY), is_fallback=20), None, "임베딩"),
    "답변 때 임베딩이 꺼짐": (retrieval(TWENTY), with_summary(qa(ANSWERS), is_fallback=1), "임베딩"),
    "틀린 줄을 지움": (retrieval(TWENTY) | {"questions": TWENTY[:17]}, None, "다릅니다"),
    "답변의 줄을 지움": (retrieval(TWENTY), qa(ANSWERS) | {"questions": ANSWERS[:19]}, "다릅니다"),
    "임베딩 모델을 안 적던 결과": (retrieval(TWENTY, embed_reference_sha256=None), None, "임베딩 모델을 적지"),
    "두 결과의 모델이 다름": (retrieval(TWENTY), qa(ANSWERS, embed_reference_sha256="b" * 64), "서로 다릅니다"),
    "볼 수 있는 정답이 없음": (retrieval([question(1, reachable=False), question(2, reachable=False)]), None, "볼 수 있는 문항이 하나도"),
    "문장마다 재지 않던 결과": (retrieval(TWENTY), qa(ANSWERS, citation_min_overlap=None), "문장마다"),
    "차례가 바뀜": (qa(ANSWERS), None, "검색 결과"),
    "점수 매길 문항 없음": (retrieval([question(1, category="acl_block")]), None, "하나도"),
}


def test_the_later_answers_decide_when_the_search_result_is_the_same(command):
    """같은 검색 결과에 답변만 다시 재면 평가의 때가 같음. 무작위 번호가 최신을 정해 샌 답변이 깨끗한 앞 줄에 묻히던 것(26차 71줄)."""
    async def go(run, owner, write):
        found = write(retrieval(TWENTY, ago=timedelta(hours=9)))
        for n in range(8):
            leaky_now = n % 2 == 0
            rows = [answer(1, leaks=["H"]), *ANSWERS[1:]] if leaky_now else ANSWERS
            said, _ = await run(found, qa(rows, ago=timedelta(hours=8 - n)))
            assert ("SECURITY_VIOLATION" in said) == leaky_now, n
    command(go)


def test_a_new_search_with_old_answers_does_not_bury_a_later_leak(command):
    async def go(run, owner, write):
        old, new = write(retrieval(TWENTY, ago=timedelta(hours=9))), write(retrieval(TWENTY, ago=timedelta(hours=3)))
        first, leaked = write(qa(ANSWERS, ago=timedelta(hours=8))), write(qa([answer(1, leaks=["H"]), *ANSWERS[1:]], ago=timedelta(hours=1)))
        assert "SECURITY_VIOLATION" in (await run(old, leaked))[0]
        with pytest.raises(cmd.Refused, match="가장 새 답변"):
            await run(new, first)
        said, rows = await run(new, leaked)
        assert len(rows) == 2 and "SECURITY_VIOLATION" in said
        said, rows = await run(new, qa(ANSWERS, ago=timedelta(minutes=5)))
        assert len(rows) == 3 and "it_service: 바꿀 수 있습니다." in said
    command(go)


def test_results_that_mean_nothing_here_are_refused_with_what_to_do(command):
    async def go(run, owner, write):
        for name, (found, answered, said) in REFUSED.items():
            with pytest.raises(cmd.Refused, match=said) as refused:
                await run(found, answered)
            assert any(word in str(refused.value) for word in ("주세요", "넣")), name
        assert await owner.fetchval("SELECT count(*) FROM pack_eval_run") == 0
    command(go)


def test_results_count_only_for_the_rules_they_were_measured_with(command):
    """보기 규칙이나 역할의 A급을 바꾼 회사도 그 값으로 잰 결과는 넣음. 다른 값으로 잰 누수 0건은 뜻이 없음. 보이는 것과 상관없는 값(역할의 이름)은 괜찮음."""
    async def go(run, owner, write):
        async def save(key, value):
            await owner.execute("INSERT INTO system_setting (setting_key, setting_value) VALUES ($1, $2::jsonb) ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value", key, json.dumps(value))
        roles, view = (DEFAULTS[key].model_dump(mode="json") for key in ("roles", "document_view_permissions"))
        opened = copy.deepcopy(roles)
        opened["roles"]["EMPLOYEE"]["grade_a"] = ["own_dept"]
        for key, changed, back in (("roles", opened, roles), ("document_view_permissions", view | {"rules": view["rules"][:1]}, view)):
            await save(key, changed)
            with pytest.raises(cmd.Refused, match="--settings"):
                await run(retrieval(TWENTY))
            now = {name: parse_setting(name, changed) if name == key else DEFAULTS[name] for name in ("document_view_permissions", "roles")}
            said, rows = await run(retrieval(TWENTY, view_rules_sha=view_rules_sha(now["document_view_permissions"], now["roles"])))
            assert len(rows) == 1 and "it_service: 바꿀 수 있습니다." in said, key
            await owner.execute("TRUNCATE pack_eval_run")
            await save(key, back)
        roles["roles"]["EMPLOYEE"]["name"] = "직원"
        await save("roles", roles)
        assert len((await run(retrieval(TWENTY)))[1]) == 1
    command(go)


def test_the_model_of_the_stored_vectors_is_the_one_measured(command):
    async def go(run, owner, write):
        async def swapped(status, current):
            await save_record(owner, SwapRecord("s-1", status, Model("m-1", "t", MODEL, 512), Model("m-2", "t", "b" * 64, 512), current=current))
        said, (row,) = await run(retrieval(TWENTY), qa(ANSWERS, today="2026-12-01"))
        assert "견주지 못했습니다" in said and "임베딩 m-1, 기준일 2026-12-28 · 2026-12-01, 답변 LLM l-1" in said
        assert json.loads(row["detail"])["ran_with"] == {"embed_model": "m-1", "today": ["2026-12-28", "2026-12-01"], "llm_model": "l-1", "embed_model_checked": False}
        await swapped("finished", "new")
        with pytest.raises(cmd.Refused, match="다른 임베딩 모델"):
            await run(retrieval(TWENTY))
        said, _ = await run(retrieval(TWENTY, embed_reference_sha256="b" * 64))
        assert "넣음" in said and "견주지 못했습니다" not in said
        await swapped("reembedding", "new")
        with pytest.raises(cmd.Refused, match="바꾸는 중"):
            await run(retrieval(TWENTY, embed_reference_sha256="b" * 64))
    command(go)


def test_only_the_batch_account_records(command, monkeypatch):
    async def go(run, owner, write):
        batch = cmd.os.environ["DATABASE_URL"]
        monkeypatch.setenv("DATABASE_URL", batch.replace("rag_batch", "rag_app"))
        with pytest.raises(cmd.Refused, match="rag_batch"):
            await run(retrieval(TWENTY))
        conn = await asyncpg.connect(batch)  # 넣은 줄은 고치지도 지우지도 못함(26차 68줄)
        try:
            for sql in ("UPDATE pack_eval_run SET passed = true", "DELETE FROM pack_eval_run"):
                with pytest.raises(asyncpg.InsufficientPrivilegeError):
                    await conn.execute(sql)
        finally:
            await conn.close()
    command(go)
