"""올린 사규와 부딪치는 조항 찾기: 같은 일을 말하는 두 줄의 숫자가 다르면 후보. 모델을 부르지 않고, 조각의 닮음은 이미 셈한 임베딩으로 DB 가 셈.

- 견주는 것: 사규끼리, 둘 다 A급이 아님, 상대는 현행 판, 함께 검색되는 팩, 두 문서를 함께 볼 수 있는 부서가 있음(부서 세칙끼리는 독자적: 사용자 12-28).
- 게시 트랜잭션 앞에서 문서를 잠그지 않고 돎. 같은 때 올린 두 문서는 서로의 새 판을 못 봄.
- 이미 등록한 쌍과, 담당자가 "충돌 아님"으로 답했고 두 줄이 모두 그대로인 것은 **자르기 전에** 뺌: 뒤에 빼면 답한 것이 자리를 차지해 다음 것이 안 나옴.
- 줄의 글은 할 일에 넣지 않음(`rag_shared/knowledge_tasks.py`).
"""
import asyncio
import json
import logging
import time
from collections.abc import Iterable, Mapping, Sequence, Set
from dataclasses import dataclass, field
from itertools import product
from typing import Any, NamedTuple
from uuid import UUID

import asyncpg

from rag_pipeline.job_setting import JobError
from rag_shared import metrics
from rag_shared.clause_numbers import Line, Weights, likeness, lines_of
from rag_shared.current_version import current_predicate, today_kst
from rag_shared.knowledge_tasks import KIND, VERSION_PAIR, open_tasks, registered_sql
from rag_shared.policy.document_view import Viewer, can_view
from rag_shared.policy.protection import department_only, derivable, share_readers
from rag_shared.policy.protection_sql import derivable_sql
from rag_shared.policy_settings.document_conflicts import DocumentConflicts
from rag_shared.source_check import security_level
from rag_shared.sql import render

log = logging.getLogger(__name__)

CHECK_LIMIT_S = 5.0  # 찾기 하나의 상한
WEIGHTS_PERIOD_S = 3600.0
NEAR_CHUNKS, LINES_PER_DOC, DOCS_PER_UPLOAD = 30, 3, 10  # 조각마다 견줄 상대 조각 · 상대 문서마다 줄 쌍 · 상대 문서. 넘친 것은 닮음이 낮은 것부터 버림
RULES = "official_policy"

_OTHERS_SQL = """
SELECT d.doc_id, d.current_version_id, d.doc_type, d.security_level, d.allowed_depts
FROM document d JOIN document_version v ON v.version_id = d.current_version_id
WHERE d.doc_type = {rules} AND d.doc_id <> {doc_id} AND {derivable} AND {current} AND (d.knowledge_pack = {pack}::text OR 'base' IN (d.knowledge_pack, {pack}::text))
  AND NOT EXISTS (SELECT FROM knowledge_assertion ka WHERE {registered} AND ka.subject_key = {doc_id} AND ka.object_key = d.doc_id)
"""
# 색인은 어림이라 쓰지 않음(두 WITH 를 먼저 만들어 둠). 글을 벡터로 바꾸는 것도 조각마다 한 번만
_NEAR_SQL = """
WITH mine AS MATERIALIZED (SELECT n, e::halfvec AS e FROM unnest($1::text[]) WITH ORDINALITY AS u(e, n)),
     theirs AS MATERIALIZED (SELECT c.chunk_id, c.doc_id, c.content, c.embedding FROM chunk c WHERE c.version_id = ANY($2::uuid[]))
SELECT m.n - 1 AS n, t.chunk_id, t.doc_id, t.content
FROM mine m CROSS JOIN LATERAL (SELECT o.*, o.embedding <=> m.e AS distance FROM theirs o ORDER BY distance, o.chunk_id LIMIT $4) t WHERE 1 - t.distance >= $3
"""
_ANSWERED_SQL = f"""
SELECT payload_json::text FROM review_task
WHERE task_type = '{KIND}' AND target_type = '{VERSION_PAIR}' AND status = 'rejected' AND payload_json -> 'docs' ? $1
"""
_CORPUS_SQL = """
SELECT c.content FROM chunk c JOIN document d ON d.doc_id = c.doc_id AND d.current_version_id = c.version_id WHERE d.doc_type = {rules} AND {derivable}
"""


class Place(NamedTuple):
    """줄 하나가 있는 자리."""
    chunk_id: str
    index: int
    line: Line


class Match(NamedTuple):
    likeness: float
    kinds: list[str]
    mine: Place
    other_id: str
    theirs: Place

    @property
    def digests(self) -> tuple[str, frozenset[str]]:
        """같은 두 줄인지: 상대 문서와 두 줄의 해시. 어느 쪽을 올렸든 같음."""
        return self.other_id, frozenset((self.mine.line.sha256, self.theirs.line.sha256))


@dataclass
class ConflictWeights:
    """한 프로세스의 워커들이 같이 쓰는 드문 글자의 무게. 아직 못 만들었으면 모두 같은 무게(그때는 21건 가운데 10건: 놓치는 것은 늘지 않고 헛짚음만 늚)."""
    now: Weights = field(default_factory=Weights)

    async def refresh(self, pool) -> None:
        sql, args = render(_CORPUS_SQL, rules=RULES, derivable=derivable_sql())
        async with pool.acquire() as conn:
            texts = [row["content"] for row in await conn.fetch(sql, *args)]
        self.now = await asyncio.to_thread(Weights.of, texts)

    async def watch(self, pool) -> None:
        """새것이 다 될 때까지 옛것을 씀. 셈은 스레드에서: 사규가 많으면 몇 초라 다른 업로드를 세움."""
        while True:
            try:
                await self.refresh(pool)
            except Exception as exc:  # noqa: BLE001
                log.warning("드문 글자의 무게를 새로 만들지 못함. 앞의 것을 계속 씀", extra={"event": "conflict_check.weights_failed", "code": type(exc).__name__})
            await asyncio.sleep(WEIGHTS_PERIOD_S)


@dataclass(frozen=True)
class Upload:
    """견줄 새 판."""
    doc_id: str
    pack: str
    access: Mapping[str, Any]  # 문서의 지금 열람 값. 새 문서면 머리말
    chunks: Sequence[tuple[str, str]]  # (chunk_id, 글)
    vectors: Sequence[Any]
    uploader_view: Viewer | None  # 올린 사람이 접수한 때 볼 수 있던 범위. 모르면 None
    is_rule: bool  # 견줄 문서인지: 사규이고, 문서도 새 판의 머리말도 A급이 아님


@dataclass(frozen=True)
class Checked:
    """찾은 것: 상대 문서 → (그때의 판, 줄 쌍들), 게시하지 않고 검수로 돌릴지."""
    found: Mapping[str, tuple[str, list[Match]]] = field(default_factory=dict)
    hold: bool = False

    async def open_tasks(self, conn, doc_id: str, version_id: UUID, dept_owner: str) -> None:
        """새 판을 넣은 트랜잭션 안에서 상대 문서마다 할 일 하나."""
        await open_tasks(conn, VERSION_PAIR, [
            (f"{version_id} {other}", dept_owner, "numbers_differ",
             {"docs": sorted((doc_id, other)), "versions": {doc_id: str(version_id), other: other_version},
              "found": [{"kinds": m.kinds, "lines": {doc: {"chunk_id": at.chunk_id, "line": at.index, "sha256": at.line.sha256}
                                                     for doc, at in ((doc_id, m.mine), (other, m.theirs))}} for m in matches]})
            for other, (other_version, matches) in self.found.items()])


NOTHING = Checked()


# --- 셈(DB 없음) ----------------------------------------------------------------------------------------------


def _left(deadline: float) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError
    return left


def _places(chunk_id: str, text: str) -> list[Place]:
    return [Place(chunk_id, index, line) for index, line in enumerate(lines_of(text)) if line.values]


@dataclass(frozen=True)
class Scale:
    """두 줄이 같은 일을 말하는지 재는 자와, 멈출 때."""
    weights: Weights
    line_min: float
    deadline: float
    vectors: dict[Line, dict[str, float]] = field(default_factory=dict)

    def vector(self, line: Line) -> dict[str, float]:
        if line not in self.vectors:
            self.vectors[line] = self.weights.vector(line)
        return self.vectors[line]

    def likeness(self, a: Line, b: Line) -> float:
        return likeness(self.vector(a), self.vector(b))


def matches(chunks: Sequence[tuple[str, str]], near: Iterable[Mapping[str, Any]], scale: Scale) -> list[Match]:
    """닮은 두 줄 가운데 같은 종류의 숫자가 하나도 안 겹치는 것 모두. `near` 는 조각의 차례 `n` 과 가까운 상대 조각."""
    mine, theirs, found = [_places(*chunk) for chunk in chunks], {}, []
    for row in near:
        _left(scale.deadline)
        if row["chunk_id"] not in theirs:
            theirs[row["chunk_id"]] = _places(row["chunk_id"], row["content"])
        differing = [(kinds, a, b) for a, b in product(mine[row["n"]], theirs[row["chunk_id"]]) if (kinds := a.line.differs_from(b.line))]
        found += [Match(score, kinds, a, row["doc_id"], b) for kinds, a, b in differing if (score := scale.likeness(a.line, b.line)) >= scale.line_min]
    return found


def unanswered(found: Iterable[Match], answered: set) -> dict[str, list[Match]]:
    """답한 것을 뺀 줄 쌍: 상대 문서 → 닮은 순. 문서도 닮은 순이고, 겹쳐 자른 조각의 같은 줄은 하나로."""
    taken, left = set(answered), {}
    for match in sorted(found, key=lambda m: (-m.likeness, m.mine[:2], m.theirs[:2])):
        if match.digests not in taken:
            taken.add(match.digests)
            left.setdefault(match.other_id, []).append(match)
    return left


def best(left: Mapping[str, list[Match]], first: Set[str]) -> dict[str, list[Match]]:
    """문서 열과 문서마다 줄 쌍 셋. `first` 의 문서부터: 못 보는 문서들이 자리를 차지해 볼 수 있는 것이 빠지지 않게."""
    ordered = sorted(left, key=lambda doc_id: doc_id not in first)  # 같은 쪽끼리는 닮은 순 그대로
    return {doc_id: left[doc_id][:LINES_PER_DOC] for doc_id in ordered[:DOCS_PER_UPLOAD]}


# --- 찾기 -----------------------------------------------------------------------------------------------------


async def _fetch(conn, deadline: float, sql: str, *args) -> list:
    await conn.execute("SELECT set_config('statement_timeout', $1, true)", str(int(_left(deadline) * 1000) + 1))
    return await conn.fetch(sql, *args)


async def _answered(conn, deadline: float, doc_id: str) -> set:
    """담당자가 "충돌 아님"으로 답한 (상대 문서, 두 줄의 해시)."""
    answered = set()
    for row in await _fetch(conn, deadline, _ANSWERED_SQL, doc_id):
        payload = json.loads(row["payload_json"])
        [other] = set(payload["docs"]) - {doc_id}
        answered |= {(other, frozenset(line["sha256"] for line in item["lines"].values())) for item in payload["found"]}
    return answered


def _seen_by_uploader(upload: Upload, other: Mapping[str, Any]) -> bool:
    if upload.uploader_view is None:
        return not department_only(other["security_level"])
    return can_view(upload.uploader_view, other)


async def _find(conn, upload: Upload, policy: DocumentConflicts, scale: Scale) -> Checked:
    deadline = scale.deadline
    async with conn.transaction(isolation="repeatable_read", readonly=True):
        sql, args = render(_OTHERS_SQL, rules=RULES, doc_id=upload.doc_id, pack=upload.pack, derivable=derivable_sql(), current=current_predicate(today_kst()), registered=registered_sql("ka"))
        others = {row["doc_id"]: row for row in await _fetch(conn, deadline, sql, *args) if share_readers(upload.access, row)}
        near = await _fetch(conn, deadline, _NEAR_SQL, [v if isinstance(v, str) else str(list(v)) for v in upload.vectors],
                            [row["current_version_id"] for row in others.values()], policy.chunk_similarity_min, NEAR_CHUNKS)
        answered = await _answered(conn, deadline, upload.doc_id)
    left = unanswered(await asyncio.to_thread(matches, upload.chunks, near, scale), answered)
    # 올린 사람이 볼 수 없는 문서 때문에 검수로 가면 그런 문서가 있다는 것을 알게 됨. 볼 수 있는 범위를 모르면 돌리지 않고, 전 직원에게 열린 문서부터 담음
    seen = {doc_id for doc_id in left if _seen_by_uploader(upload, others[doc_id])}
    hold = policy.on_upload == "hold" and bool(upload.uploader_view and seen)
    return Checked({doc_id: (str(others[doc_id]["current_version_id"]), some) for doc_id, some in best(left, seen).items()}, hold)


async def check(conn, upload: Upload, policy: DocumentConflicts, weights: Weights) -> Checked:
    """게시 앞에서. 못 끝내도 올린 문서를 잃지 않음: `notify` 면 그대로 게시, `hold` 면 확인하지 못한 것이라 검수로."""
    if policy.on_upload == "off" or not upload.is_rule:
        return NOTHING
    try:
        return await _find(conn, upload, policy, Scale(weights, policy.line_similarity_min, time.monotonic() + CHECK_LIMIT_S))
    except (asyncpg.PostgresConnectionError, asyncpg.InterfaceError, ConnectionError, JobError):  # 작업의 일시 오류
        raise
    except Exception as exc:  # noqa: BLE001
        log.warning("부딪치는 조항 찾기를 끝내지 못함", exc_info=True, extra={"event": "conflict_check.not_finished", "code": type(exc).__name__})
        metrics.conflict_check_unfinished()
        return Checked(hold=policy.on_upload == "hold")


def upload_of(p, doc: Mapping[str, Any] | None, vectors: Mapping[str, Any], uploader_view: Viewer | None) -> Upload:
    """처리 계획(`Processed`)과 지금 문서에서."""
    head = {"security_level": security_level(p.meta), "allowed_depts": p.meta["allowed_depts"]}
    access = doc or head
    return Upload(p.meta["doc_id"], p.meta["knowledge_pack"], access, [(c.chunk_id, c.content) for c in p.chunks],
                  [p.reuse.get(c.chunk_id) or vectors[c.embed_text] for c in p.chunks], uploader_view,
                  p.meta["doc_type"] == RULES and all(derivable(values["security_level"]) for values in (access, head)))
