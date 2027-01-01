"""조건을 달리해 잰 것을 문항마다 한 줄로 잇고 짝으로 견줍니다. DB · LLM 을 부르지 않습니다.

폴더 하나에서 조건마다 아래 파일을 읽습니다. 답변과 채점은 없어도 되고, 되풀이했으면 `.r1` … 이 붙은 것을 모두 읽습니다.
  <조건>.trace.jsonl          eval_retrieval.py --trace
  <조건>.answers[.rN].jsonl   eval_qa.py --ragas-export
  <조건>.scores[.rN].jsonl    eval_ragas.py --cache

같은 폴더에 씁니다. 앞의 둘에는 질문 · 본문 · 답변이 들어 저장소 밖 폴더만 받습니다.
  joined.jsonl   문항 × 조건 × 되풀이마다 한 줄: 질문, 더한 낱말, 조각마다 채널의 순위 · 점수 · RRF 몫 · 넘김 · 인용 · 정답, 판정, 답변, 점수와 까닭
  questions.md   같은 것을 사람이 읽는 표로
  compare.json   평균과 짝 비교만(글 없음)

조건의 이름은 파일 이름의 앞부분이고 맨 앞이 기준입니다. 기본은 넓히기의 셋(`off` · `flat` · `hierarchical`)이고, 모델을 견줄 때는 `--conditions rule,model` 처럼 줍니다.
견주는 법: 문항마다 되풀이를 평균해 기준과의 차이를 내고, 부호 바꾸기 검정과 95% 구간(문항을 다시 뽑음). 여럿을 견주면 지표마다 Holm 으로 고침.
찾기의 지표는 질문자가 정답을 모두 볼 수 있는 문항만. 채점은 둘 다 답한 문항끼리 견주고, 요점 포함률은 답하지 않은 것을 0 으로 센 값도 냄.

사용: python scripts/eval_compare.py <폴더> [--conditions 기준,견줄 것,…]
"""
import argparse
import json
import random
import re
import statistics
from pathlib import Path

from eval_ragas import ALL_METRICS, input_fingerprint, outside_repo

CONDITIONS = ("off", "flat", "hierarchical")
SEARCH = ("recall5", "rr10", "ndcg5", "evidence_recall")
LANES = {"keyword": "키워드", "expansion": "넓힌 낱말", "related_documents": "대표 사규", "vector": "벡터", "graph": "그래프"}
FLIPS, DRAWS = 10_000, 5_000


def lines(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").split("\n") if line.strip()]  # splitlines 는 원문의 U+2028 에서도 가름


def repeats(folder: Path, condition: str, kind: str) -> dict[int, dict[str, dict]]:
    """되풀이 번호 → 문항 → 줄. 번호가 없는 파일은 1 로 읽음."""
    found = {}
    for path in folder.glob(f"{condition}.{kind}*.jsonl"):
        if m := re.fullmatch(rf"{condition}\.{kind}(?:\.r(\d+))?\.jsonl", path.name):
            found[int(m[1] or 1)] = {row["id"]: row for row in lines(path) if row["key"].startswith("main:")}
    return dict(sorted(found.items()))


def _merge_score_row(prev: dict, row: dict) -> dict:
    scores = dict(prev.get("scores") or {})
    for metric, value in (row.get("scores") or {}).items():
        if value is not None or metric not in scores:
            scores[metric] = value
    reasons = (prev.get("reasons") or {}) | (row.get("reasons") or {})
    merged = prev | row | {"scores": scores, "reasons": reasons}
    if merged.get("point_hits") is None and prev.get("point_hits") is not None:
        merged["point_hits"] = prev["point_hits"]
    return merged


def _load_score_bucket(path: Path) -> dict[tuple[str, str], dict]:
    bucket: dict[tuple[str, str], dict] = {}
    for row in lines(path):
        inp_fp = row.get("input_fingerprint")
        if not row.get("key", "").startswith("main:") or row.get("error") or not isinstance(inp_fp, str) or not inp_fp:
            continue
        slot = (row["id"], inp_fp)
        prev = bucket.get(slot)
        bucket[slot] = _merge_score_row(prev, row) if prev and prev.get("fingerprint") == row.get("fingerprint") else row
    return bucket


def score_repeats(folder: Path, condition: str) -> dict[int, dict[tuple[str, str], dict]]:
    """되풀이 번호 → (문항 ID, input_fingerprint) → 채점 줄.
    `input_fingerprint` 가 없거나 오류가 난 줄은 제외하고, 같은 `(id, input_fingerprint, fingerprint)` 의
    일부 지표 재채점은 합치며, 새 `fingerprint` 가 뒤에 오면 최신 채점으로 바꿈."""
    found: dict[int, dict[tuple[str, str], dict]] = {}
    for path in folder.glob(f"{condition}.scores*.jsonl"):
        if m := re.fullmatch(rf"{condition}\.scores(?:\.r(\d+))?\.jsonl", path.name):
            found[int(m[1] or 1)] = _load_score_bucket(path)
    return dict(sorted(found.items()))


def _matched_score(answer: dict | None, score_bucket: dict[tuple[str, str], dict], case_id: str) -> dict:
    """현재 답변이 `answered` 이고 채점 입력 식별값(`input_fingerprint`)이 일치할 때만 점수와 사유를 연결함."""
    if not answer or answer.get("result") != "answered":
        return {}
    return score_bucket.get((case_id, input_fingerprint(answer)), {})


def join(folder: Path, conditions: tuple[str, ...] = CONDITIONS) -> list[dict]:
    rows = []
    for condition in conditions:
        if not (path := folder / f"{condition}.trace.jsonl").exists():
            continue
        answers, scores = repeats(folder, condition, "answers"), score_repeats(folder, condition)
        for trace in lines(path):
            for repeat in answers or (None,):
                answer = answers.get(repeat, {}).get(trace["id"])
                score = _matched_score(answer, scores.get(repeat, {}), trace["id"])
                if answer and answer["sent"] != (sent := [c["chunk_id"] for c in sorted((c for c in trace["chunks"] if c["sent"]), key=lambda c: c["sent"])]) and answer["sent"]:
                    raise SystemExit(f"{condition} {trace['id']}: 답변이 받은 조각이 찾기의 기록과 다릅니다({len(answer['sent'])} · {len(sent)}). 같은 날짜와 설정으로 다시 재세요")
                cited = set(answer["cited"]) if answer else set()
                rows.append(trace | {
                    "condition": condition,
                    "repeat": repeat, "chunks": [c | {"cited": c["chunk_id"] in cited} for c in trace["chunks"]],
                    "answer": answer and {"result": answer["result"], "text": answer["answer_text"], "reused": answer["reused"]},
                    "scores": score.get("scores") or {}, "point_hits": score.get("point_hits"), "reasons": score.get("reasons") or {}})
    return rows


def searchable(row: dict) -> bool:
    """찾기를 채점하는 문항: 정답이 있고 질문자가 모두 볼 수 있음(eval_retrieval 의 닿는 문항)."""
    return row["category"] not in ("acl_block", "insufficient_evidence") and row["mode"] != "history_view" and bool(row["expected"]) and row["reachable"]


def measured(rows: list[dict]) -> dict[str, dict[str, dict[str, float]]]:
    """지표 → 조건 → 문항 → 되풀이의 평균."""
    seen: dict[str, dict[str, dict[str, list[float]]]] = {}

    def add(metric, row, value):
        if value is not None:
            seen.setdefault(metric, {}).setdefault(row["condition"], {}).setdefault(row["id"], []).append(value)
    for row in rows:
        if searchable(row):
            for metric in SEARCH:
                add(metric, row, row["metrics"][metric])
        for metric in ALL_METRICS:
            add(metric, row, row["scores"].get(metric))
        if row["answer"] and searchable(row):  # 채점이 실패한 답은 0 이 아니라 뺌
            add("answer_point_coverage_or_0", row, row["scores"].get("answer_point_coverage") if row["answer"]["result"] == "answered" else 0.0)
    return {metric: {c: {i: statistics.mean(v) for i, v in by_id.items()} for c, by_id in found.items()} for metric, found in seen.items()}


def paired(diffs: list[float]) -> dict:
    rnd, total = random.Random(0), abs(sum(diffs))
    p = sum(abs(sum(d if rnd.random() < .5 else -d for d in diffs)) >= total - 1e-9 for _ in range(FLIPS)) / FLIPS
    drawn = sorted(statistics.fmean(rnd.choices(diffs, k=len(diffs))) for _ in range(DRAWS))
    return {"n": len(diffs), "diff": round(statistics.fmean(diffs), 4), "low": round(drawn[int(DRAWS * .025)], 4), "high": round(drawn[int(DRAWS * .975) - 1], 4),
            "better": sum(d > 1e-9 for d in diffs), "worse": sum(d < -1e-9 for d in diffs), "p": round(p, 4)}


def holm(ps: list[float]) -> list[float]:
    """작은 p 부터 남은 수를 곱하고, 앞의 것보다 작아지지 않게."""
    out, least = [0.0] * len(ps), 0.0
    for rank, i in enumerate(sorted(range(len(ps)), key=ps.__getitem__)):
        least = out[i] = max(least, min(1.0, ps[i] * (len(ps) - rank)))
    return out


def compare(rows: list[dict], base_name: str = CONDITIONS[0]) -> dict:
    out = {}
    for metric, by_condition in measured(rows).items():
        base = by_condition.get(base_name, {})
        against = {c: paired([v - base[i] for i, v in found.items() if i in base]) for c, found in by_condition.items() if c != base_name and base.keys() & found.keys()}
        for result, p in zip(against.values(), holm([a["p"] for a in against.values()])):
            result["p_holm"] = round(p, 4)
        out[metric] = {"mean": {c: {"n": len(v), "value": round(statistics.fmean(v.values()), 4)} for c, v in by_condition.items()}, f"against_{base_name}": against}
    return out


def cell(text) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")


def lane(chunk: dict, name: str) -> str:
    at = chunk["lanes"].get(name)
    return "" if at is None else f"{at['rank']}위" + (f" ({at['score']:.3f})" if at["score"] is not None else "") + f" → {at['share']:.5f}"


def page(rows: list[dict]) -> str:
    """문항마다 조건을 나란히. 채널의 칸은 `순위 (점수) → RRF 몫`."""
    out, by_id = ["# 문항마다 본 찾기와 답변", "", "채널의 칸은 `순위 (점수) → RRF 몫`입니다. BM25 점수는 낱말이 늘면 커지므로 조건끼리는 순위로 견줍니다.", ""], {}
    for row in rows:
        by_id.setdefault(row["id"], {}).setdefault(row["condition"], []).append(row)
    for case_id, conditions in by_id.items():
        first = next(iter(conditions.values()))[0]
        out += [f"## {case_id} {first['question']}", "", f"{first['category']} · {first['actor']} · 정답 {', '.join(first['expected']) or '없음'}{'' if first['reachable'] else ' (질문자가 볼 수 없음)'}", ""]
        for condition, repeated in conditions.items():
            row = repeated[0]
            shown = [name for name in LANES if any(name in c["lanes"] for c in row["chunks"])]
            pieces = " · ".join(f"{p['piece']} {'-' if p['value'] is None else round(p['value'], 3)}(기준 {p['min']})" for p in row["pieces"])
            out += [f"### {condition} ({row['strategy']})", "",
                    f"- 맞은 용어: {', '.join(f'{c['term']}({'·'.join(c['said'])})' for c in row['concepts']) or '없음'}",
                    f"- 더한 낱말: {', '.join(t['token'] for t in row['added']) or '없음'}", f"- 판정: {'근거 부족' if row['lacking'] else '근거 있음'} · {pieces}", "",
                    f"| | 문서 | 조항 | {' | '.join(LANES[n] for n in shown)} | RRF | 넘김 · 인용 · 정답 |", f"|{'---|' * (len(shown) + 5)}"]
            for i, c in enumerate(row["chunks"], 1):
                marks = [f"E{c['sent']}" if c["sent"] else "", "인용" if any(r["chunks"][i - 1]["cited"] for r in repeated) else "", "정답" if c["expected"] else ""]
                out.append(f"| {i} | {cell(c['title'])} | {cell(c['section'])} | {' | '.join(lane(c, n) for n in shown)} | {c['rrf']:.5f} | {' · '.join(filter(None, marks))} |")
            for r in repeated:
                if r["answer"]:
                    scores = " · ".join(f"{name} {value}" for name, value in r["scores"].items())
                    out += ["", f"**답 {r['repeat']}**{' (기준과 넘긴 글이 같아 그 답을 씀)' if r['answer']['reused'] else ''} {r['answer']['result']}: {r['answer']['text']}", "", f"점수: {scores or '없음'}"]
                    if r["reasons"]:
                        out += ["", "<details><summary>채점의 까닭</summary>", "", "```json", json.dumps(r["reasons"], ensure_ascii=False, indent=1), "```", "", "</details>"]
            out.append("")
    return "\n".join(out) + "\n"


def main(folder: Path, conditions: tuple[str, ...] = CONDITIONS) -> dict:
    folder, base = outside_repo(folder), conditions[0]
    rows = join(folder, conditions)
    if not any(row["condition"] == base for row in rows):
        raise SystemExit(f"{folder} 에 {base}.trace.jsonl 이 없습니다")
    (folder / "joined.jsonl").write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")
    (folder / "questions.md").write_text(page(rows), encoding="utf-8")
    result = compare(rows, base)
    (folder / "compare.json").write_text(json.dumps(result, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    for metric, found in result.items():
        print(metric, " ".join(f"{c} {m['value']}(n {m['n']})" for c, m in found["mean"].items()))
        for condition, a in found[f"against_{base}"].items():
            print(f"  {condition} - {base} {a['diff']:+.4f} [{a['low']:+.4f}, {a['high']:+.4f}] p {a['p']} Holm {a['p_holm']} 좋아짐 {a['better']} 나빠짐 {a['worse']} n {a['n']}")
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="조건을 달리해 잰 것을 문항마다 잇고 견줌")
    parser.add_argument("folder", type=Path, help="조건마다의 결과가 든 폴더(저장소 밖)")
    parser.add_argument("--conditions", type=lambda raw: tuple(raw.split(",")), default=CONDITIONS, help="쉼표로 이은 조건의 이름. 맨 앞이 기준")
    args = parser.parse_args()
    main(args.folder, args.conditions)
