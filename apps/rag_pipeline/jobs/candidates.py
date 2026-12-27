"""회사가 올린 문서에서 사전 후보를 LLM 으로 뽑아 검수함에 넣음(계정 `rag_pipeline`, 02 아키텍처 v2.0 34줄 · 16차 4절 #1).

- 판마다 한 번. 본 판은 `pipeline_checkpoint('llm_candidates')` 한 행에 적음. 새 판이 먼저이고, 답을 못 받은 판은 뒤로 미뤄 `MAX_TRIES` 번까지.
- 문서마다 대기 중인 할 일을 다시 세어 회사가 정한 수에 이르면 멈춤. 멈춘 까닭과 버린 후보의 수는 결과 줄에 남음.
- 사전은 바꾸지 않음(승인이 바꾸고 그때 `dict_update` 가 남음). 사람이 한 일이 아니라 이벤트 로그에 쓰지 않고, 운영 로그에도 글 · 용어 · 번호를 쓰지 않음.
"""
import json
import logging
import re
import time
from collections import Counter
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from datetime import date
from typing import Any

from rag_pipeline import candidate_store as store
from rag_pipeline.candidate_answer import MAX_ITEMS, MAX_PIECES, Answer, Dropped, Found, merged, messages, pieces
from rag_pipeline.jobs import JobConfigError, Tally, job_setting, skip_failed
from rag_shared.current_version import today_kst
from rag_shared.dictionary_lock import lock_dictionary
from rag_shared.llm import LLMClient, LLMFailed
from rag_shared.llm_config import LLMConfig
from rag_shared.llm_policy import EXTRACTION_FIELDS, InputScope
from rag_shared.policy_settings.candidate_extraction import CandidateExtractionPolicy
from rag_shared.policy_settings.request_limits import RequestLimitsPolicy

log = logging.getLogger(__name__)
NAME = "llm_candidates"
BUDGET_S = 1800.0  # 넘으면 하던 문서까지만
ANSWER_TIMEOUT_S, ANSWER_TOKENS = 90.0, 2048
LIMIT_S = BUDGET_S + MAX_PIECES * ANSWER_TIMEOUT_S + 300
MAX_TRIES = 3  # 답을 받지 못한 판을 다시 보는 횟수
MAX_SILENT = 3  # 연달아 이만큼 답을 못 받으면 LLM 이 멈춘 것으로 봄
SERVER_TROUBLE = re.compile(r"provider_http_(401|403|404|408|429|5\d\d)")  # 문서 탓이 아닌 응답
CHANGED = "source_changed"
SAVE_SQL = """
INSERT INTO pipeline_checkpoint (pipeline_name, metadata_json) VALUES ($1, $2::jsonb)
ON CONFLICT (pipeline_name) DO UPDATE SET metadata_json = EXCLUDED.metadata_json, last_processed_at = now()
"""


class _Stop(Exception):
    """남은 문서를 보지 않고 끝냄. 까닭은 결과 줄의 `stopped`."""


@dataclass
class Seen:
    """확인 기록. shortcut: 본 판을 모두 적어 문서 1만 개면 0.4MB, 문서가 수만 개인 회사가 생기면 표로 옮김."""
    done: list[str] = field(default_factory=list)
    failed: dict[str, int] = field(default_factory=dict)  # 답을 못 받은 판 → 횟수
    night: str = ""
    docs: int = 0  # 그 밤에 본 문서. 실패해 다시 부른 실행도 이어서 셈

    @classmethod
    async def load(cls, conn, today: date) -> "Seen":
        """이제 현행이 아닌 판은 뺌."""
        saved = await conn.fetchval("SELECT metadata_json::text FROM pipeline_checkpoint WHERE pipeline_name = $1", NAME)
        seen = cls(**json.loads(saved)) if saved else cls()
        rows = await conn.fetch("SELECT current_version_id::text AS v FROM document WHERE current_version_id = ANY($1::uuid[])", [*seen.done, *seen.failed])
        current = {r["v"] for r in rows}
        docs = seen.docs if seen.night == today.isoformat() else 0
        return cls([v for v in seen.done if v in current], {v: n for v, n in seen.failed.items() if v in current}, today.isoformat(), docs)

    def finish(self, version_id: str) -> None:
        self.failed.pop(version_id, None)
        self.done.append(version_id)

    async def save(self, conn) -> None:
        await conn.execute(SAVE_SQL, NAME, json.dumps(asdict(self)))


@dataclass
class _Run:
    conn: object
    llm: LLMClient
    policy: CandidateExtractionPolicy
    limits: RequestLimitsPolicy
    today: date
    seen: Seen
    tally: Tally
    counts: Counter
    dropped: Counter
    silent: int = 0

    async def go(self) -> None:
        try:
            await self.every_doc()
        finally:
            if not self.conn.is_closed():
                await self.seen.save(self.conn)

    async def every_doc(self) -> None:
        deadline = time.monotonic() + BUDGET_S
        rows = await store.waiting(self.conn, self.today, self.seen.done)
        for row in sorted(rows, key=lambda r: self.seen.failed.get(r["version_id"], 0)):  # 같은 횟수끼리는 새 판 먼저
            if self._blocked(row):
                self.counts["blocked"] += 1
                continue
            await self._check_room(deadline)
            failed = self.tally.failed
            with skip_failed(self.conn, self.tally):
                await self._one(row["version_id"])
            if self.tally.failed > failed:
                self._try_later(row["version_id"])
        if self.counts["blocked"] and not self.counts["docs"]:
            raise _Stop(self._policy_reason())

    def _blocked(self, row: Mapping[str, Any]) -> bool:
        """전송 정책이 이 등급 · 팩을 막는지. 막힌 문서는 본 것으로 치지 않아, 회사가 열면 그때 봄."""
        return not self.llm.policy_allows_field("candidate_extraction", row["knowledge_pack"], (row["security_level"],), "evidence", fields=EXTRACTION_FIELDS)

    def _policy_reason(self) -> str:
        return f"transfer_policy_{self.llm.cfg.llm_transfer_policy.status}"  # unconfigured · invalid · loaded(이 쓰임새를 적지 않음)

    async def _check_room(self, deadline: float) -> None:
        if (waiting := await store.open_tasks(self.conn)) >= self.policy.open_limit:
            self.tally.more["open_tasks"] = waiting
            raise _Stop("open_limit")
        if self.seen.docs >= self.policy.docs_per_night:
            raise _Stop("docs_per_night")
        if time.monotonic() >= deadline:
            raise _Stop("time")

    async def _one(self, version_id: str) -> None:
        basis = await store.read_basis(self.conn, self.today, version_id)
        if basis is None:  # 목록을 읽은 뒤 바뀌었거나, 판의 머리말이 A급
            return
        try:
            found = await self._ask(version_id, basis)
        except LLMFailed as e:
            await self._not_answered(version_id, e)
            return
        self.silent = 0
        self._looked_at_one()
        await self._put(version_id, basis, found)

    def _looked_at_one(self) -> None:
        self.counts["docs"] += 1
        self.seen.docs += 1

    async def _ask(self, version_id: str, basis: store.Basis) -> list[Found]:
        async def check_before_sending() -> None:
            if await store.read_basis(self.conn, self.today, version_id) != basis:
                raise LLMFailed("LLM_UNAVAILABLE", CHANGED)

        known, parts = basis.known(), pieces(basis.body)
        self.counts["cut"] += len(parts) > MAX_PIECES
        grades = tuple(dict.fromkeys((basis.doc["security_level"], *(c["security_level"] for c in known))))
        scope = InputScope("candidate_extraction", "", basis.doc["knowledge_pack"], grades, EXTRACTION_FIELDS, check_before_sending)
        items = []
        for text in parts[:MAX_PIECES]:
            answer = await self.llm.parse(messages(basis.doc["title"], text, known), Answer, scope=scope, timeout_s=ANSWER_TIMEOUT_S, max_tokens=ANSWER_TOKENS)
            items += answer.items
        return merged(items)

    async def _not_answered(self, version_id: str, error: LLMFailed) -> None:
        if error.detail == CHANGED:
            self.counts["changed"] += 1
            return
        if error.detail.startswith("egress_"):
            self.counts["blocked"] += 1
            return
        log.warning("LLM 의 답을 받지 못함", extra={"event": "candidates.no_answer", "code": f"{error.code}:{error.detail}"})
        self.silent += 1
        self._looked_at_one()
        down = not error.sent or SERVER_TROUBLE.fullmatch(error.detail) is not None
        if not down:
            self._try_later(version_id)
        await self.seen.save(self.conn)
        if down or self.silent >= MAX_SILENT:
            self.tally.failed += 1
            raise _Stop("llm_down")

    def _try_later(self, version_id: str) -> None:
        self.seen.failed[version_id] = tries = self.seen.failed.get(version_id, 0) + 1
        if tries >= MAX_TRIES:
            self.seen.finish(version_id)
        self.counts["gave_up" if tries >= MAX_TRIES else "retry"] += 1

    async def _put(self, version_id: str, basis: store.Basis, found: list[Found]) -> None:
        """사전과 문서를 잠근 뒤(승인 · 게시와 같은 차례) 바탕이 그대로인지 다시 보고 넣음. 기록 전에 죽으면 다음 밤에 같은 후보가 나오고 대기 중이라 버려짐."""
        async with self.conn.transaction():
            await lock_dictionary(self.conn)
            await self.conn.execute(store.LOCK_DOC_SQL, basis.doc["doc_id"])
            if await store.read_basis(self.conn, self.today, version_id) != basis:
                self.counts["changed"] += 1
                return
            put, dropped = await self._insert_all(store.Judge(basis, self.limits), found)
        self.tally.done += put
        self.dropped.update(dropped)
        self.seen.finish(version_id)
        await self.seen.save(self.conn)

    async def _insert_all(self, judge: store.Judge, found: list[Found]) -> tuple[int, Counter]:
        put, dropped = 0, Counter()
        for item in found:
            why = "too_many" if put == MAX_ITEMS else await self._insert(judge, item)
            if why is None:
                put += 1
            else:
                dropped[why] += 1
        return put, dropped

    async def _insert(self, judge: store.Judge, item: Found) -> str | None:
        """넣지 않았으면 그 까닭."""
        try:
            await store.insert(self.conn, judge.candidate(item), judge.doc["dept_owner"], self.policy.retry_days)
        except Dropped as e:
            return e.reason
        return None


def _llm() -> LLMClient | None:
    """환경 변수의 LLM. 주소가 없으면 None."""
    try:
        cfg = LLMConfig.from_env()
        return LLMClient(cfg, approve=cfg.llm_transfer_policy.approval()) if cfg.llm_url else None
    except ValueError as e:
        raise JobConfigError(str(e)) from None


async def _extract(conn, tally: Tally, counts: Counter, dropped: Counter) -> None:
    policy = await job_setting(conn, "candidate_extraction")
    if not policy.enabled:
        raise _Stop("disabled")
    if (llm := _llm()) is None:
        raise _Stop("no_llm")
    try:
        today, limits = today_kst(), await job_setting(conn, "request_limits")
        await _Run(conn, llm, policy, limits, today, await Seen.load(conn, today), tally, counts, dropped).go()
    finally:
        await llm.close()


async def llm_candidates(conn, tally: Tally) -> None:
    """`done` 은 넣은 후보 수. 끝까지 봤으면 `stopped` 는 null."""
    counts, dropped = Counter({"docs": 0}), Counter()
    tally.more["stopped"] = None
    try:
        await _extract(conn, tally, counts, dropped)
    except _Stop as e:
        tally.more["stopped"] = str(e)
        log.info("후보 추출을 멈춤", extra={"event": "candidates.stopped", "code": str(e)})
    finally:
        tally.more |= {**+counts, "docs": counts["docs"], "dropped": dict(dropped)}
