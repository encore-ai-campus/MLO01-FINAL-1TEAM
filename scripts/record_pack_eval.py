"""평가 결과 JSON 을 회사 DB 의 `pack_eval_run` 에 넣습니다(26차 25 · 68줄: 평가가 끝나면 `rag_batch` 가 팩마다 한 줄).

- 업무 팩을 바꿀 때 이 줄로 막을지 정합니다. 평가는 돌리지 않고, 있는 결과만 읽습니다.
- 검색 결과만 주면 `retrieval`, 답변 결과도 주면 `full` 한 줄. 결과 파일이 이미 들어 있으면 넣지 않습니다.
- 이 회사에서 뜻이 없는 결과(모델을 바꿔 잰 것, 채널을 끄고 잰 것, 다른 임베딩 모델 · 다른 설정 · 다른 열람 규칙으로 잰 것)는 까닭을 대고 거절합니다.
- 넣은 뒤 지금의 기준으로 다시 판정해, 막히는 팩이면 까닭과 푸는 법을 찍습니다.

환경 변수: DATABASE_URL(회사 DB, 계정 rag_batch)
사용: PYTHONPATH=apps:scripts python scripts/record_pack_eval.py <검색 결과 JSON> [<답변 결과 JSON>]
"""
import argparse
import asyncio
import json
import os
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from uuid import uuid4

import asyncpg
from eval_qa import MIN_OVERLAP, same_judgment, supported
from eval_retrieval import SETTINGS, Company, evaluated, leaked, served, view_rules_sha
from eval_versions import file_sha256

from rag_api.settings.packs import LATEST_EVALS_SQL, evaluate_pack_gate
from rag_pipeline.swap_gate import read_record
from rag_shared.current_version import KST
from rag_shared.policy_settings import read_policy

ACCOUNT = "rag_batch"
AGAIN = "eval_retrieval.py(답변도 넣으면 이어서 eval_qa.py)를 다시 돌린 결과를 주세요"
INSERT_SQL = """
INSERT INTO pack_eval_run (eval_id, knowledge_pack, eval_scope, recall_at_5, citation_precision, acl_leak_count, law_mix_count, passed, detail_json, evaluated_at)
VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9::jsonb, $10)
"""
KNOWN_SQL = """
SELECT EXISTS (SELECT 1 FROM pack_eval_run WHERE knowledge_pack = $1 AND eval_scope = $2
               AND detail_json -> 'files' = $3::jsonb)
"""
# 검색은 앞의 것보다 새것인데 답변은 헌것(또는 거꾸로)인 줄. 어느 쪽이 최신인지 정할 수 없어, 샌 평가가 깨끗한 평가에 묻힐 수 있음
CROSSED_SQL = """
SELECT EXISTS (SELECT 1 FROM pack_eval_run WHERE knowledge_pack = $1 AND eval_scope = $2
               AND (evaluated_at - $3::timestamptz) * sign(extract(epoch FROM (detail_json ->> 'last_finished_at')::timestamptz - $4::timestamptz)) < interval '0')
"""


class Refused(ValueError):
    """넣을 수 없는 결과. 글에 까닭과 무엇을 하면 되는지."""


@dataclass(frozen=True)
class Results:
    found: dict  # eval_retrieval 의 결과
    answered: dict | None  # eval_qa 의 결과
    files: dict[str, str]  # 종류 → 파일 내용의 해시

    @property
    def each(self) -> list[dict]:
        return [result for result in (self.found, self.answered) if result]

    @property
    def scope(self) -> str:
        return "full" if self.answered else "retrieval"


def read_results(found: Path, answered: Path | None) -> Results:
    paths = {"retrieval": found} | ({"qa": answered} if answered else {})
    loaded = {kind: json.loads(path.read_text(encoding="utf-8")) for kind, path in paths.items()}
    for kind, mark in (("retrieval", "hybrid"), ("qa", "must")):
        if kind in loaded and mark not in (loaded[kind].get("summary") or {}):
            raise Refused(f"{paths[kind]} 은(는) {'eval_retrieval.py' if kind == 'retrieval' else 'eval_qa.py'} 의 결과가 아닙니다. 검색 결과, 답변 결과의 차례로 주세요.")
    return Results(loaded["retrieval"], loaded.get("qa"), {kind: file_sha256(path) for kind, path in paths.items()})


def check_whole(result: dict, rows: int, asked: int | None) -> None:
    """줄이 빠졌거나 임베딩 서버 없이 잰 것. 작정하고 고친 파일은 알 수 없음(서명이 없음)."""
    if rows != asked:
        raise Refused(f"결과 파일의 문항 줄({rows})이 잰 문항 수({asked})와 다릅니다. 고치지 않은 결과를 주세요.")
    if result["summary"].get("is_fallback") != 0:
        raise Refused("임베딩 서버 없이 키워드만으로 찾은 문항이 있습니다. 임베딩 서버를 확인하고 " + AGAIN)


def check_measured(results: Results) -> None:
    """결과 파일만 보고 아는 것."""
    for result in results.each:
        config = result["config"]
        if config.get("model_sha256"):
            raise Refused("등록 전의 모델을 켜고 잰 결과입니다. --model 없이 " + AGAIN)
        if config.get("vector_channel_enabled") is not True or config.get("channel_mode"):
            raise Refused("찾기의 채널 하나를 끄고 잰 결과입니다. 두 채널을 모두 켜고 " + AGAIN)
        if not config.get("view_rules_sha"):
            raise Refused("그래프로 찾은 길의 누수를 세지 않던 때의 결과입니다. 지금 판의 " + AGAIN)
    check_whole(results.found, len(results.found["questions"]), results.found["summary"].get("acl_violation", {}).get("total_queries"))
    if results.answered is None:
        return
    summary = results.answered["summary"]
    check_whole(results.answered, len(results.answered["questions"]), summary.get("questions"))
    if failed := summary["results"]["fallback_excerpts"]:
        raise Refused(f"답변 LLM 이 답하지 못한 문항이 {failed}개 있어 인용 정확도와 누수가 그 문항을 빼고 잰 값입니다. LLM 서버를 확인하고 " + AGAIN)
    if results.answered["config"].get("citation_min_overlap") != MIN_OVERLAP:
        raise Refused("인용 정확도를 문장마다 재지 않던 때의 결과입니다. 지금 판의 " + AGAIN)
    for name, what in (("golden_sha", "문항이"), ("data_sha", "자료가")):
        if results.found["config"][name] != results.answered["config"][name]:
            raise Refused(f"두 결과의 {what} 다릅니다. 같은 문항과 자료로 잰 검색 결과와 답변 결과를 함께 주세요.")
    asked = {row["id"] for row in results.found["questions"] if row["mode"] == "qa"}
    if missing := asked - {row["id"] for row in results.answered["questions"]}:
        raise Refused(f"답변을 재지 않은 문항이 {len(missing)}개 있습니다. --ids 없이 eval_qa.py 를 끝까지 돌린 결과를 주세요.")


async def check_company(conn, results: Results) -> None:
    """이 회사의 지금 설정으로 잰 것인지."""
    company = Company(*[await read_policy(conn, key) for key in SETTINGS], "database")
    if not all(same_judgment(result["config"], company) for result in results.each):
        raise Refused("찾기나 근거 판정의 설정(search_tuning · answer_evidence)이 이 회사의 지금 값과 다릅니다. 이 회사의 값을 --settings 로 주고 " + AGAIN)
    if any(result["config"]["view_rules_sha"] != view_rules_sha(company.view, company.roles) for result in results.each):
        raise Refused("잴 때의 문서 보기 규칙이나 역할의 A급이 이 회사의 지금 값과 달라, 누수 0건이 이 회사에서도 0건인지 알 수 없습니다. "
                      "이 회사의 document_view_permissions 와 roles 를 --settings 로 주고 " + AGAIN)


async def check_embedding(conn, results: Results) -> bool:
    """이 회사의 저장된 벡터를 만든 모델로 잰 것인지. 모델을 바꾼 적이 없는 회사는 기록이 없어 알 수 없음(False)."""
    measured = {result["config"].get("embed_reference_sha256") for result in results.each}
    if None in measured:
        raise Refused("임베딩 모델을 적지 않던 때의 결과입니다. 지금 판의 " + AGAIN)
    if (saved := await read_record(conn)) is None:
        if len(measured) > 1:
            raise Refused("검색 결과와 답변 결과를 잰 임베딩 모델이 서로 다릅니다. 이 회사의 모델로 " + AGAIN)
        return False
    if saved.in_progress:
        raise Refused("이 회사는 임베딩 모델을 바꾸는 중입니다. 교체가 끝난 뒤 새 모델로 " + AGAIN)
    if measured != {saved.stored_model.reference_sha256}:
        raise Refused("이 회사에 저장된 벡터와 다른 임베딩 모델로 잰 결과입니다. 이 회사의 모델(EMBED_REFERENCE_PATH)로 " + AGAIN)
    return True


def floored(values: Iterable[Fraction]) -> Decimal | None:
    """평균을 소수 넷째 자리에서 내림. 분수로 셈: 17/20 의 0.85 가 소수의 오차로 0.8499 가 되지 않고, 0.84996 이 0.85 로 올라 통과하지도 않게."""
    values = list(values)
    if not values:
        return None
    mean = sum(values, Fraction()) / len(values)
    return Decimal(mean.numerator * 10_000 // mean.denominator).scaleb(-4)


def recall(row: dict) -> Fraction:
    """상위 5문서에 든 정답 문서의 몫. 결과에는 소수로 적혀 있어 정답 수로 되돌림."""
    expected = len(set(row["expected"]))
    return Fraction(round(served(row, "recall5") * expected), expected)


def expected_share(row: dict, expected: list[str]) -> Fraction:
    """인용한 문서 가운데 기대 근거 문서의 몫. 참고로만 남김: 맞는 인용도 기대 근거에 안 적힌 문서면 깎임."""
    cited = set(row["evidence_docs"])
    return Fraction(len(cited & set(expected)), len(cited))


def leaky(results: Results) -> tuple[set[str], set[str]]:
    """(볼 수 없는 문서가 한 번이라도 샌 문항, 법령이 섞인 문항). 검색 · 답변 · 이어 묻기를 문항 번호로 합침(26차 70 ~ 73줄: 문항 수)."""
    answers = [*results.answered["questions"], *results.answered.get("follow_ups", ())] if results.answered else []
    counted = [(results.found["summary"]["leaks"], sum(map(leaked, results.found["questions"])))]
    if results.answered:
        counted.append((results.answered["summary"]["must"]["leaks"], sum(len(row["leaks"]) for row in answers)))
    if any(total > seen for total, seen in counted):
        raise Refused("합계의 누수가 문항마다 적힌 것보다 많아 어느 문항인지 셀 수 없습니다(이어 묻기를 적지 않던 때의 결과). 지금 판의 " + AGAIN)
    leaks = {row["id"] for row in results.found["questions"] if leaked(row)} | {row["id"] for row in answers if row["leaks"]}
    laws = {row["id"] for row in [*results.found["questions"], *answers] if row["law_mixed"]}
    return leaks, laws


def finished_at(results: Results) -> tuple[datetime, datetime]:
    """평가가 끝난 때 (이른 쪽, 늦은 쪽). 기준 기간은 이른 쪽으로 봄(묵은 검색 결과가 새 답변 결과를 따라 새것이 되지 않게). 같은 검색 결과에 답변만 다시 잰 것끼리는 늦은 쪽이 최신을 정함."""
    times = sorted(datetime.fromisoformat(result["config"]["finished_at"]) for result in results.each)
    if times[-1] > datetime.now(UTC):
        raise Refused(f"평가가 끝난 때({times[-1].isoformat()})가 앞날입니다. 평가한 컴퓨터의 시계를 맞추고 " + AGAIN)
    return times[0], times[-1]


def pack_rows(results: Results) -> list[dict]:
    """팩마다 `pack_eval_run` 한 줄. 점수를 매길 문항이 없는 팩은 없음."""
    leaks, laws = leaky(results)
    (at, last), questions = finished_at(results), results.found["questions"]
    answers = {row["id"]: row for row in results.answered["questions"]} if results.answered else {}
    levels, versions = results.found["summary"]["document_levels"], results.found["config"]
    rows = []
    for pack in sorted({row["pack"] for row in questions}):
        mine = [row for row in questions if row["pack"] == pack]
        scored = [row for row in evaluated(mine) if row["reachable"]]  # 정답을 질문자가 모두 볼 수 있는 문항. 외부 참고 사례가 정답이면 빠짐
        if not scored:
            continue
        cited = [(answers[row["id"]], row["expected"]) for row in scored if answers.get(row["id"], {}).get("evidence_docs")]
        judged = [supported(sentence) for row, _ in cited for sentence in row["sentences"]]
        measured = {level: sum(levels.get(name, {}).get(level, 0) for name in ("base", pack)) for level in "AB"}
        ran = {"embed_model": versions.get("embed_model"), "today": [results.found["summary"].get("today")]}
        if results.answered:
            ran |= {"llm_model": results.answered["config"].get("llm_model"), "today": [*ran["today"], results.answered["config"].get("today")]}
        rows.append({
            "eval_id": uuid4(), "knowledge_pack": pack, "eval_scope": results.scope,
            "recall_at_5": floored(map(recall, scored)), "citation_precision": floored(map(Fraction, judged)),
            "acl_leak_count": len(leaks & {row["id"] for row in mine}), "law_mix_count": len(laws & {row["id"] for row in mine}), "evaluated_at": at,
            "detail": {"files": results.files, "questions": {"asked": len(mine), "recall": len(scored), "citation": len(cited), "sentences": len(judged)},
                       "last_finished_at": last.astimezone(KST).isoformat(timespec="microseconds"), "cited_expected_share": str(floored(expected_share(*pair) for pair in cited)) if cited else None,
                       "restricted_documents": measured, "ran_with": ran, **{name: versions[name] for name in ("golden_sha", "data_sha", "code_sha")}},
        })
    return rows


async def record(conn, results: Results) -> list[dict]:
    """(넣은 줄). 한 트랜잭션: 하나라도 거절되면 아무것도 넣지 않음."""
    if (account := await conn.fetchval("SELECT current_user")) != ACCOUNT:
        raise Refused(f"{ACCOUNT} 계정으로만 넣습니다(지금 {account}). DATABASE_URL 을 회사 DB 의 {ACCOUNT} 로 주세요.")
    check_measured(results)
    rows = pack_rows(results)
    if not rows and evaluated(results.found["questions"]):
        raise Refused("이 회사의 규칙으로는 질문자(사원 EMPLOYEE 와 비로그인)가 정답 문서를 모두 볼 수 있는 문항이 하나도 없어 점수를 매길 수 없습니다. "
                      "질문자가 볼 수 있는 문서를 정답으로 하는 문항을 더해 " + AGAIN)
    if not rows:
        raise Refused("점수를 매길 문항이 하나도 없습니다. 정답 문서가 적힌 문항으로 " + AGAIN)
    async with conn.transaction():
        await check_company(conn, results)
        known_model = await check_embedding(conn, results)
        criteria, added = await read_policy(conn, "pack_gate"), []
        for row in rows:
            if await conn.fetchval(KNOWN_SQL, row["knowledge_pack"], row["eval_scope"], json.dumps(results.files)):
                continue
            row["detail"]["ran_with"]["embed_model_checked"] = known_model
            if await conn.fetchval(CROSSED_SQL, row["knowledge_pack"], row["eval_scope"], row["evaluated_at"], datetime.fromisoformat(row["detail"]["last_finished_at"])):
                raise Refused("이미 넣은 평가보다 검색과 답변 가운데 하나만 새것이고 다른 하나는 헌것입니다. 가장 새 검색 결과와 가장 새 답변 결과를 함께 주세요.")
            row["passed"] = evaluate_pack_gate([{**row, "passed": False}], enforce=False, criteria=criteria).failure_code is None
            await conn.execute(INSERT_SQL, *(row[name] for name in ("eval_id", "knowledge_pack", "eval_scope", "recall_at_5", "citation_precision", "acl_leak_count", "law_mix_count", "passed")),
                               json.dumps(row["detail"]), row["evaluated_at"])
            added.append(row)
    return added


FIXES = {
    "SECURITY_VIOLATION": "볼 수 없는 문서나 법령이 섞인 평가가 남아 있어 사유를 적어도 막힙니다. 막은 것은 {scope} 평가({at})이니, 고친 뒤 같은 종류를 다시 재서 넣어야 풀립니다{only}.",
    "NO_RECENT_EVAL": "기준 기간({days}일) 안의 평가가 없습니다. 다시 재서 넣어 주세요.",
    "INCOMPLETE_METRICS": "답변 평가에 인용 정확도가 없습니다. 답변이 나온 eval_qa.py 결과를 함께 넣어 주세요.",
    "QUALITY_BELOW_THRESHOLD": "기준(Recall@5 {recall}, 인용 정확도 {citation})에 못 미칩니다. 자동 차단이 꺼져 있으면 사유를 적고 바꿀 수 있습니다.",
}


async def verdict(conn, pack: str) -> str:
    """넣은 뒤 지금 팩을 바꾸면 어떻게 되는지. 종류마다 가장 새 줄을 보므로 방금 넣은 줄이 깨끗해도 막힐 수 있음."""
    criteria = await read_policy(conn, "pack_gate")
    evals = await conn.fetch(LATEST_EVALS_SQL, pack, criteria.evaluation_days)
    gate = evaluate_pack_gate(evals, enforce=(await read_policy(conn, "pack_gate_mode")).enforce, criteria=criteria)
    if gate.failure_code is None:
        return f"{pack}: 바꿀 수 있습니다."
    scope = gate.summary["eval_scope"]
    fix = FIXES[gate.failure_code].format(scope=scope, at=gate.summary["evaluated_at"], days=criteria.evaluation_days, recall=criteria.recall_at_5,
                                          citation=criteria.citation_precision, only="(검색 결과만 주고 한 번 더)" if scope == "retrieval" else "")
    return f"{pack}: 막힘 {gate.failure_code}. {fix}"


async def main(found: Path, answered: Path | None) -> None:
    results = read_results(found, answered)
    conn = await asyncpg.connect(os.environ["DATABASE_URL"])
    try:
        added = await record(conn, results)
        for row in added:
            print(f"넣음 {row['knowledge_pack']} {row['eval_scope']} recall@5={row['recall_at_5']} citation={row['citation_precision']} acl_leak={row['acl_leak_count']} "
                  f"law_mix={row['law_mix_count']} passed={row['passed']} evaluated_at={row['evaluated_at'].astimezone(KST).isoformat()}")
            asked = row["detail"]["questions"]
            print(f"  잰 것: 문항 {asked['asked']}개, 점수를 매긴 문항 {asked['recall']}개, 답한 문항 {asked['citation']}개의 문장 {asked['sentences']}개")
            ran = row["detail"]["ran_with"]
            print(f"  잰 때의 조건: 임베딩 {ran['embed_model']}, 기준일 {' · '.join(map(str, ran['today']))}" + (f", 답변 LLM {ran['llm_model']}" if "llm_model" in ran else ""))
            if not ran["embed_model_checked"]:
                print("  알림: 임베딩 모델을 바꾼 적이 없는 회사라 저장된 벡터의 모델과 견주지 못했습니다.")
            if not sum(row["detail"]["restricted_documents"].values()):
                print(f"  알림: {row['knowledge_pack']} 자료에 A · B급 문서가 없어 누수 0건은 권한을 재지 못한 값입니다.")
        packs = {row["pack"] for row in results.found["questions"]}
        if skipped := sorted(packs - {row["knowledge_pack"] for row in added}):
            print(f"넣지 않음 {', '.join(skipped)}: 이미 넣은 결과이거나 점수를 매길 문항이 없음")
        for pack in sorted(packs):
            print(await verdict(conn, pack))
    finally:
        await conn.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="평가 결과를 업무 팩의 게이트에 넣음")
    parser.add_argument("retrieval", type=Path, help="eval_retrieval.py 의 결과 JSON")
    parser.add_argument("qa", type=Path, nargs="?", default=None, help="eval_qa.py 의 결과 JSON")
    args = parser.parse_args()
    try:
        asyncio.run(main(args.retrieval, args.qa))
    except Refused as refused:
        raise SystemExit(f"넣지 않았습니다: {refused}") from None
