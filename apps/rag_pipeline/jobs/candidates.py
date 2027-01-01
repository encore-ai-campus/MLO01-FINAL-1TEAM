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
from copy import deepcopy
from dataclasses import asdict, dataclass, field
from datetime import date
from typing import Any

from rag_pipeline import candidate_store as store, document_pii
from rag_pipeline.candidate_answer import KNOWN_MAX, MAX_ITEMS, MAX_PIECES, Answer, Dropped, Found, merged, messages, pieces
from rag_pipeline.jobs import JobConfigError, Tally, job_setting, skip_failed
from rag_shared.current_version import today_kst
from rag_shared.dictionary_lock import lock_dictionary
from rag_shared.llm import LLMClient, LLMFailed
from rag_shared.llm_config import LLMConfig
from rag_shared.llm_policy import EXTRACTION_FIELDS, InputScope
from rag_shared.policy_settings.candidate_extraction import CandidateExtractionPolicy

log = logging.getLogger(__name__)
NAME = "llm_candidates"
LIMIT_S = 1800.0  # 작업 전체. 새벽 묶음의 `maintain` 이 이만큼까지 기다림
BUDGET_S = LIMIT_S - 60  # 이때까지 답을 못 받은 문서는 다음 밤에 처음부터
ANSWER_TIMEOUT_S, ANSWER_TOKENS = 90.0, 2048
MAX_TRIES = 3  # 답을 받지 못한 판을 다시 보는 횟수
MAX_SILENT = 3  # 연달아 이만큼 답을 못 받으면 LLM 이 멈춘 것으로 봄
SERVER_TROUBLE = re.compile(r"provider_http_(401|403|404|408|429|5\d\d)")  # 문서 탓이 아닌 응답
CHANGED = "source_changed"
SAVE_SQL = """
INSERT INTO pipeline_checkpoint (pipeline_name, metadata_json) VALUES ($1, $2::jsonb)
ON CONFLICT (pipeline_name) DO UPDATE SET metadata_json = EXCLUDED.metadata_json,
    last_processed_at = CASE WHEN $3 THEN now() ELSE pipeline_checkpoint.last_processed_at END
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

    async def save(self, conn, *, worked: bool = True) -> None:
        """`worked` 가 거짓이면 처리한 시각을 두어, 멈춰서 한 건도 못 본 밤이 지표에서 돈 것으로 보이지 않게 함."""
        await conn.execute(SAVE_SQL, NAME, json.dumps(asdict(self)), worked)


@dataclass
class _Run:
    conn: object
    llm: LLMClient
    policy: CandidateExtractionPolicy
    rules: store.Rules
    today: date
    seen: Seen
    tally: Tally
    counts: Counter
    dropped: Counter
    silent: int = 0
    deadline: float = 0.0
    withheld: set[str] = field(default_factory=set)  # 전송 정책이 막아 보내지 않은 용어. 결과 줄에는 수만

    async def go(self) -> None:
        """처리한 시각은 후보를 넣을 때와, 더 볼 것이 없어 끝났을 때만 적음."""
        self.deadline, ended = time.monotonic() + BUDGET_S, False
        try:
            await self.every_doc()
            ended = True
        finally:
            if not self.conn.is_closed():
                await self.seen.save(self.conn, worked=ended)

    async def every_doc(self) -> None:
        rows = await store.waiting(self.conn, self.today, self.seen.done)
        for row in sorted(rows, key=lambda r: self.seen.failed.get(r["version_id"], 0)):  # 같은 횟수끼리는 새 판 먼저
            if self._blocked(row):
                self.counts["blocked"] += 1
                continue
            await self._check_room()
            failed = self.tally.failed
            with skip_failed(self.conn, self.tally):
                await self._one(row["version_id"])
            if self.tally.failed > failed:
                self._try_later(row["version_id"])
        if self.counts["blocked"] and not self.counts["docs"]:
            raise _Stop(self._policy_reason())

    def _blocked(self, row: Mapping[str, Any]) -> bool:
        """전송 정책이 이 등급 · 팩을 막는지. 막힌 문서는 본 것으로 치지 않아, 회사가 열면 그때 봄."""
        return not self._opened(row["knowledge_pack"], (row["security_level"],))

    def _policy_reason(self) -> str:
        return f"transfer_policy_{self.llm.cfg.llm_transfer_policy.status}"  # unconfigured · invalid · loaded(이 쓰임새를 적지 않음)

    async def _check_room(self) -> None:
        if (waiting := await store.open_tasks(self.conn)) >= self.policy.open_limit:
            self.tally.more["open_tasks"] = waiting
            raise _Stop("open_limit")
        if self.seen.docs >= self.policy.docs_per_night:
            raise _Stop("docs_per_night")
        self._time_left()

    def _time_left(self) -> float:
        if (left := self.deadline - time.monotonic()) <= 0:
            raise _Stop("time")
        return left

    async def _read(self, version_id: str) -> store.Basis | None:
        return await store.read_basis(self.conn, self.today, version_id, self.rules)

    async def _one(self, version_id: str) -> None:
        basis = await self._read(version_id)
        if basis is None:  # 목록을 읽은 뒤 바뀌었거나, 판의 머리말이 A급이거나 읽을 수 없음
            self.counts["skipped"] += 1
            return
        known = self._known(basis)
        try:
            found = await self._ask(basis, known)
        except LLMFailed as e:
            await self._not_answered(version_id, e)
            return
        self.silent = 0
        self._looked_at_one()
        await self._put(basis, store.Judge(basis, known, self.rules), found)

    def _looked_at_one(self) -> None:
        self.counts["docs"] += 1
        self.seen.docs += 1

    def _known(self, basis: store.Basis) -> list[Mapping[str, Any]]:
        """함께 보낼 용어. 전송 정책이 그 용어의 팩 · 등급을 열지 않았으면 용어만 빼고 문서는 보냄. 한 번에 보내는 등급은 정책의 한 줄이
        모두 열어야 하므로, 문서의 등급에 하나씩 더해 보며 함께 열린 것만."""
        together = [basis.doc["security_level"]]
        for level in sorted({c["security_level"] for c in basis.concepts}):
            if level not in together and self._opened(basis.doc["knowledge_pack"], (*together, level)):
                together.append(level)
        usable = basis.known()
        opened = [c for c in usable if c["security_level"] in together and self._opened(c["knowledge_pack"], (c["security_level"],))]
        self.withheld |= {c["concept_id"] for c in usable} - {c["concept_id"] for c in opened}
        self.counts["terms_withheld"] = len(self.withheld)
        return opened[:KNOWN_MAX]

    def _opened(self, pack: str, grades: tuple[str, ...]) -> bool:
        return self.llm.policy_allows_field("candidate_extraction", pack, grades, "evidence", fields=EXTRACTION_FIELDS)

    async def _ask(self, basis: store.Basis, known: list[Mapping[str, Any]]) -> list[Found]:
        async def check_before_sending() -> None:
            if await self._read(basis.version_id) != basis:
                raise LLMFailed("LLM_UNAVAILABLE", CHANGED)

        parts = pieces(basis.body)
        self.counts["cut"] += len(parts) > MAX_PIECES
        grades = tuple(dict.fromkeys((basis.doc["security_level"], *(c["security_level"] for c in known))))
        scope = InputScope("candidate_extraction", "", basis.doc["knowledge_pack"], grades, EXTRACTION_FIELDS, check_before_sending)
        items = []
        for text in parts[:MAX_PIECES]:
            answer = await self.llm.parse(messages(basis.doc["title"], text, known), Answer, scope=scope, timeout_s=min(ANSWER_TIMEOUT_S, self._time_left()), max_tokens=ANSWER_TOKENS)
            items += answer.items
        return merged(items)

    async def _not_answered(self, version_id: str, error: LLMFailed) -> None:
        if error.detail == CHANGED:
            self.counts["changed"] += 1
            return
        if error.detail.startswith("egress_"):
            self.counts["blocked"] += 1
            return
        self._time_left()  # 남은 시간만큼만 기다린 답은 문서 탓이 아님
        log.warning("LLM 의 답을 받지 못함", extra={"event": "candidates.no_answer", "code": f"{error.code}:{error.detail}"})
        self.silent += 1
        self._looked_at_one()
        down = not error.sent or SERVER_TROUBLE.fullmatch(error.detail) is not None
        if not down:
            self._try_later(version_id)
        if down or self.silent >= MAX_SILENT:
            self.tally.failed += 1
            raise _Stop("llm_down")

    def _try_later(self, version_id: str) -> None:
        self.seen.failed[version_id] = tries = self.seen.failed.get(version_id, 0) + 1
        if tries >= MAX_TRIES:
            self.seen.finish(version_id)
        self.counts["gave_up" if tries >= MAX_TRIES else "retry"] += 1

    async def _put(self, basis: store.Basis, judge: store.Judge, found: list[Found]) -> None:
        """사전과 문서를 잠근 뒤(승인 · 게시와 같은 차례) 바탕이 그대로인지 다시 보고, 후보와 본 판을 한 트랜잭션에 적음."""
        after = deepcopy(self.seen)
        after.finish(basis.version_id)
        async with self.conn.transaction():
            await lock_dictionary(self.conn)
            await self.conn.execute(store.LOCK_DOC_SQL, basis.doc["doc_id"])
            if await self._read(basis.version_id) != basis:
                self.counts["changed"] += 1
                return
            put, dropped = await self._insert_all(judge, found)
            await after.save(self.conn)
        self.seen = after
        self.tally.done += put
        self.dropped.update(dropped)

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
        today = today_kst()
        staff = await document_pii.staff_of(conn)
        rules = store.Rules(await job_setting(conn, "request_limits"), await job_setting(conn, "document_view_permissions"),
                            (await job_setting(conn, "input_pii_policy")).hides, staff)
        await _Run(conn, llm, policy, rules, today, await Seen.load(conn, today), tally, counts, dropped).go()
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
