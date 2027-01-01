"""학습 자료 만들기(부를 때만, 계정 `rag_pipeline`): 검수자가 표시한 답변의 후보를 숫자로만 Parquet 에 쓰고 설명서와 함께 저장소에 둠.

질문의 글은 비슷한 질문을 한 묶음으로 두는 데만 쓰고 자료에 넣지 않음. 문서 · 조각 · 답변 · 신고의 번호와 사용자 · 시각도 없음.
A급이 하나라도 있거나 등급을 모르는 답변은 통째로 뺌(답할 때와 지금 가운데 엄한 쪽). B급은 써도 되는지 원문이 없어 함께 뺌.
이 계정은 감사를 읽으므로 DB 함수가 번호를 주지 않고 차례도 감사로 만들 수 없음: 번호와 차례로는 누가 물었는지 이어지지 않음.
질문의 글로 다시 찾거나 자료가 바뀐 시각(`versions.data`)으로 답한 때를 좁히면 이어질 수 있음. 묶음을 나누려면 글이 필요해 받아들임(기본은 꺼짐).
"""
import asyncio
import hashlib
import json
import tempfile
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from itertools import combinations
from pathlib import Path
from typing import NamedTuple

from rag_pipeline.jobs import JobConfigError, check_or_config_error, job_config, job_setting
from rag_pipeline.parquet_file import ParquetWriter, file_sha256
from rag_pipeline.storage import TrainingStore, build_training_store
from rag_shared.current_version import KST
from rag_shared.models import trained_with
from rag_shared.policy.protection import department_only, derivable
from rag_shared.policy_settings import DEFAULTS, parse_setting
from rag_shared.tokenize import ConceptTerm, load_dictionary, tokenize_ko

SLOT = "ranking"
SAME_QUESTION = 0.9  # 낱말이 이만큼 겹치면 같은 묶음(MLOps 설계초안 v0.2 234줄 "근중복 질의 … >= 0.90")
NUMBERS = {"bm25": "float", "keyword_rank": "int", "cosine": "float", "vector_rank": "int", "graph_rank": "int", "rrf": "float"}  # 답변 기록의 후보 숫자
COLUMNS = {"answer": "int", "group": "int", "label": "text", "graph": "bool", "handed": "bool", "useful": "bool", **NUMBERS}
VERSIONS = ("code", "prompt", "dictionary", "embedding", "data", "policy")
ANSWERS_SQL = "SELECT question, evidence_label, golden, strategy, is_fallback, levels, candidates::text AS candidates, versions::text AS versions FROM fn_training_answers()"
TERMS_SQL = "SELECT canonical_term, synonyms FROM ontology_concept WHERE status = 'approved' AND is_active"
TUNING_VERSION_SQL = "SELECT version FROM system_setting WHERE setting_key = 'search_tuning'"
SAVED_TUNINGS_SQL = """
SELECT (detail_json ->> 'after_version')::int AS version, detail_json ->> 'after' AS value FROM auth_audit_log
WHERE action = 'policy_update' AND detail_json ->> 'key' = 'search_tuning'
"""


class Answer(NamedTuple):
    """함수가 준 한 줄. 조각과 문서의 번호는 없음."""
    question: str
    evidence_label: str
    golden: bool
    strategy: str
    is_fallback: bool
    levels: list[str | None]  # 모든 찾기의 후보의 등급, 답할 때와 지금. 앞의 찾기에만 A급이 있어도 그 답변은 빠짐
    candidates: list[dict]  # 답을 정한 마지막 찾기의 것
    versions: dict


@dataclass(frozen=True)
class Now:
    """지금의 값. 배운 때와 다르면 모델이 쓰이지 않으므로, 같은 값으로 찾은 답변만 자료가 됨."""
    embedding: str
    tuning: str
    tunings: dict[int, str]  # 설정의 판 → 찾는 값의 해시
    dictionary: str

    def why_not(self, answer: Answer, *, golden: bool) -> str | None:
        """이 답변을 빼는 까닭. 등급은 어느 것이었는지 적지 않음. `golden` 은 그 묶음에 재는 문항이 있는지."""
        if not all(map(derivable, answer.levels)) or any(map(department_only, answer.levels)):
            return "grade"
        if golden:  # 재는 문항으로 배우지 않음(MLOps 설계초안 v0.2 234줄)
            return "golden"
        if answer.is_fallback or not answer.candidates:
            return "channel_failed"
        saved = answer.versions["policy"].get("search_tuning", 0)
        if (answer.versions["embedding"], self.tunings.get(saved)) != (self.embedding, self.tuning):
            return "other_settings"
        return None


@dataclass(frozen=True)
class Material:
    """자료가 되는 답변과 그 묶음 번호, 뺀 답변의 까닭마다의 수."""
    answers: list[Answer]
    group_of: list[int]
    left_out: Mapping[str, int]


async def _answers(conn) -> list[Answer]:
    rows = await conn.fetch(ANSWERS_SQL)
    return [Answer(**{**row, "levels": row["levels"] or [], "candidates": json.loads(row["candidates"]), "versions": json.loads(row["versions"])}) for row in rows]


async def _now(conn, embed_model: str) -> Now:
    terms = [(r["canonical_term"], tuple(r["synonyms"])) for r in await conn.fetch(TERMS_SQL)]
    await asyncio.to_thread(load_dictionary, [ConceptTerm(*term) for term in terms], "training")  # 묶음을 나누는 데만
    tuning = trained_with.of_tuning(await job_setting(conn, "search_tuning"))
    # 지금 쓰는 판은 설정에서: 저장한 감사가 장기 보관으로 떠난 뒤에도 앎
    tunings = {0: trained_with.of_tuning(DEFAULTS["search_tuning"]), await conn.fetchval(TUNING_VERSION_SQL) or 0: tuning}
    for row in await conn.fetch(SAVED_TUNINGS_SQL):
        try:
            tunings[row["version"]] = trained_with.of_tuning(parse_setting("search_tuning", row["value"]))
        except ValueError:  # 지금 코드가 읽지 못하는 옛 모양: 어떤 값이었는지 모르므로 그 판의 답변은 빠짐
            continue
    return Now(embed_model, tuning, tunings, trained_with.of_dictionary(terms))


def group_numbers(questions: list[str]) -> list[int]:
    """낱말이 많이 겹치는 질문끼리 이은 묶음의 번호. 이어진 것의 이어진 것도 한 묶음."""
    words = [frozenset(tokenize_ko(question)) for question in questions]
    group = list(range(len(words)))
    # shortcut: 모든 짝을 봄(5,000건이면 1,250만 짝). 표시가 수만 건이 되면 낱말로 먼저 추릴 것
    for i, j in combinations(range(len(words)), 2):
        if group[i] == group[j] or not (union := words[i] | words[j]):
            continue
        if len(words[i] & words[j]) >= SAME_QUESTION * len(union):
            joined, kept = group[j], group[i]
            group = [kept if g == joined else g for g in group]
    names = {g: n for n, g in enumerate(dict.fromkeys(group))}
    return [names[g] for g in group]


def chosen(answers: list[Answer], groups: list[int], now: Now) -> Material:
    """자료가 되는 답변. Golden 후보가 하나라도 든 묶음은 통째로 뺌."""
    golden = {group for answer, group in zip(answers, groups, strict=True) if answer.golden}
    reasons = [now.why_not(answer, golden=group in golden) for answer, group in zip(answers, groups, strict=True)]
    kept = [i for i, reason in enumerate(reasons) if reason is None]
    return Material([answers[i] for i in kept], [groups[i] for i in kept], Counter(filter(None, reasons)))


def rows_of(number: int, group: int, answer: Answer) -> list[dict]:
    """후보마다 한 줄. `useful` 은 고른 것만 참, 검수자가 "맞는 것이 없음"이라고 했을 때만 모두 거짓, 나머지는 빔(초안 v0.2 222줄 "미평가 행은 NULL 유지")."""
    return [{"answer": number, "group": group, "label": answer.evidence_label, "graph": answer.strategy == "graph_hybrid", "handed": chunk["handed"], "useful": chunk["useful"],
             **{name: _number(chunk[name], kind) for name, kind in NUMBERS.items()}} for chunk in answer.candidates]


def _number(value: float | None, kind: str) -> float | None:
    return float(value) if kind == "float" and value is not None else value


def _one_name(values: Iterable) -> str | None:
    """이 자료의 답변들이 쓴 판. 여럿이면 수와 해시: 이름을 다 늘어놓지 않음."""
    found = sorted({json.dumps(value, sort_keys=True) for value in values})
    if len(found) == 1 and isinstance(only := json.loads(found[0]), str | None):
        return only
    return f"mixed-{len(found)}-{hashlib.sha256(''.join(found).encode()).hexdigest()[:16]}"


def manifest_of(material: Material, now: Now, at: datetime) -> dict:
    kept = material.answers
    judged = [[chunk["useful"] is not None for chunk in answer.candidates] for answer in kept]
    return {"slot": SLOT, "made_at": at.isoformat(timespec="seconds"), "answers": len(kept), "groups": len(set(material.group_of)), "with_useful_chunks": sum(map(any, judged)),
            "rows_not_judged": sum(row.count(False) for row in judged), "useful_null": "not_judged",  # 빈 줄은 "아님"이 아님: `train_model.judged` 가 뺌
            "labels": dict(sorted(Counter(a.evidence_label for a in kept).items())), "left_out": dict(material.left_out), "grade_a": sum(not derivable(level) for a in kept for level in a.levels),
            "trained_with": {"embedding": trained_with.of_embedding(now.embedding), "search_tuning": now.tuning, "dictionary": now.dictionary},
            "versions": {name: _one_name(answer.versions[name] for answer in kept) for name in VERSIONS}}


def write(material: Material, manifest: dict, folder: Path) -> tuple[Path, bytes]:
    path = folder / "rows.parquet"
    with ParquetWriter(path, COLUMNS, {"slot": SLOT}) as out:
        for number, (group, answer) in enumerate(zip(material.group_of, material.answers, strict=True)):
            out.write(rows_of(number, group, answer))
    whole = manifest | {"file": path.name, "sha256": file_sha256(path), "rows": out.content.rows}
    return path, json.dumps(whole, ensure_ascii=False, indent=1).encode()


async def build_training_data(conn, tally) -> None:
    """만든 폴더의 주소와 표시의 수를 화면에 한 줄로. 자료가 될 답변이 없으면 만들지 않음."""
    if not (await job_setting(conn, "training_data")).enabled:
        raise JobConfigError("training_data 설정이 꺼져 있습니다")
    cfg, at = job_config(), datetime.now(KST)
    async with conn.transaction(isolation="repeatable_read", readonly=True):
        answers = await _answers(conn)
        now = await _now(conn, cfg.embed_model)
    groups = await asyncio.to_thread(group_numbers, [answer.question for answer in answers])
    material = chosen(answers, groups, now)
    kept = material.answers
    manifest = manifest_of(material, now, at)
    place = None
    if kept:
        place = await _store(cfg, material, manifest, at)
        tally.done = len(kept)
    print(json.dumps({"place": place, **{name: manifest[name] for name in ("answers", "groups", "with_useful_chunks", "labels", "left_out")}}, ensure_ascii=False), flush=True)


async def _store(cfg, material: Material, manifest: dict, at: datetime) -> str:
    if (store := build_training_store(cfg)) is None:
        raise JobConfigError("학습 자료를 둘 자리 TRAINING_STORE 가 없습니다")
    try:
        await check_or_config_error(store)
        return await asyncio.to_thread(_upload, store, material, manifest, at)
    finally:
        store.close()


def _upload(store: TrainingStore, material: Material, manifest: dict, at: datetime) -> str:
    with tempfile.TemporaryDirectory() as folder:  # 이 계정만 읽는 폴더
        path, described = write(material, manifest, Path(folder))
        return store.put(f"training/{SLOT}/{at:%Y%m%dT%H%M%S}-{file_sha256(path)[:8]}", path, described)
