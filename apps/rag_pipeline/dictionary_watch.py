"""사전이 바뀌면 지금 판 청크를 바로 맞춤(워커의 배경 루프). 서버는 몇 초 안에 질문을 새 용어로 읽으므로, 청크가 새벽 `retag` 까지 옛
낱말이면 그 용어로 묻는 질문이 "근거 부족"이 됨. 사전을 바꾸는 길이 여럿이라 바꾸는 쪽이 아니라 바뀐 것을 알아보는 여기 한 곳에 둠.

지난번에 맞춘 사전을 `pipeline_checkpoint('dictionary-applied')` 에 적고, 달라진 용어의 옛 표기 · 새 표기가 든 판만 다시 표시합니다.
지난 판 · 열람 값이 바뀐 문서 · 토큰화 규칙이 바뀐 때는 `retag` 의 몫입니다.
"""
import asyncio
import json
import logging
from dataclasses import asdict, dataclass, field

from rag_pipeline.index_dictionary import IndexDictionary, dictionary_fingerprint, index_concepts, lock_dictionary
from rag_pipeline.jobs import Tally, skip_failed
from rag_pipeline.lineage import retagging
from rag_pipeline.reservation_locks import RECONCILE_LOCK, advisory_lock
from rag_pipeline.retag_chunks import DictionaryChanged, changed_chunks, look_again, retag_one
from rag_shared.tokenize import dictionary_match_key

log = logging.getLogger(__name__)

PERIOD_S = 5.0
WATCH_KEY = "dictionary-watch"
LOCK_TIMEOUT = "1min"  # 게시나 문서를 누가 오래 잡고 있으면 새벽 `retag` 에 맡김. 기다리는 동안 용어 수정과 다른 게시도 기다림
LOAD_SQL = "SELECT metadata_json::text FROM pipeline_checkpoint WHERE pipeline_name = 'dictionary-applied'"
SAVE_SQL = """
INSERT INTO pipeline_checkpoint (pipeline_name, metadata_json) VALUES ('dictionary-applied', $1::jsonb)
ON CONFLICT (pipeline_name) DO UPDATE SET metadata_json = EXCLUDED.metadata_json, last_processed_at = now()
"""
# 단계마다 바뀐 청크가 가리키는 판의 열, 그 가운데 지금 쓰는 판
LIVE = {
    "documents": ("version_id", "SELECT version_id AS id, doc_id FROM document_version"
                                " WHERE version_id = ANY($1::uuid[]) AND version_status = 'active' ORDER BY version_id"),
    "laws": ("law_version_id", "SELECT law_version_id AS id FROM law_reference"
                               " WHERE law_version_id = ANY($1::uuid[]) AND status = 'active' ORDER BY law_version_id"),
}


@dataclass
class Applied:
    """청크를 마지막으로 맞춘 사전."""
    fingerprint: str  # 맞추는 중이면 빈 글자: 도중에 사전이 되돌아와도 이미 고친 청크를 다시 봄
    terms: dict[str, list]  # 용어 ID → [표기들, 팩, 허용 부서]: 청크 표시를 정하는 값
    changing: list[str] = field(default_factory=list)  # 맞추기 시작했지만 끝내지 못한 표기


def _terms(rows) -> dict[str, list]:
    return {r["concept_id"]: [[r["canonical_term"], *r["synonyms"]], r["knowledge_pack"], list(r["allowed_depts"])] for r in rows}


def _changed(old: dict[str, list], new: dict[str, list]) -> set[str]:
    """더해진 · 빠진 · 값이 바뀐 용어의 옛 표기와 새 표기."""
    values = [side[key] for key in old.keys() | new.keys() if old.get(key) != new.get(key) for side in (old, new) if key in side]
    return {dictionary_match_key(term) for spellings, _, _ in values for term in spellings} - {""}


async def _load(conn) -> Applied | None:
    saved = await conn.fetchval(LOAD_SQL)
    return Applied(**json.loads(saved)) if saved else None


async def _save(conn, applied: Applied) -> None:
    await conn.execute(SAVE_SQL, json.dumps(asdict(applied)))


async def _targets(conn, changed: list[str]) -> list[tuple]:
    """바뀐 표기가 든 지금 판과 켜진 법령."""
    found = []
    async with conn.transaction(isolation="repeatable_read"):  # 판과 청크를 다른 때에 읽으면 그 사이 게시된 청크의 판을 모름
        for stage, (version, live_sql) in LIVE.items():
            ids = {row[version] async for row, _, _ in changed_chunks(conn, changed, law=stage == "laws")}
            found += [(stage, row) for row in await conn.fetch(live_sql, list(ids))]
    return found


async def _wait_for_publishing(conn) -> None:
    """앞 사전을 읽고 아직 커밋하지 않은 게시가 끝나기를 기다림: 그 청크는 찾기에 보이지 않음. 용어를 켜고 끄는 문서 변경은 게시와 함께 돌 수 있음."""
    async with conn.transaction():
        await lock_dictionary(conn, shared=False)


async def _retag(conn, dictionary: IndexDictionary, changed: list[str], tally: Tally, count) -> None:
    with skip_failed(conn, tally):  # 상한 안에 끝나지 않으면 못 고친 판처럼 새벽에 맡기고 나머지를 함
        await _wait_for_publishing(conn)
    for stage, row in await _targets(conn, changed):
        with skip_failed(conn, tally):
            count(row, await retag_one(conn, dictionary, stage, row))


async def _follow(conn) -> int:
    rows, applied = await index_concepts(conn), await _load(conn)
    now = Applied(dictionary_fingerprint(rows), _terms(rows))
    if applied is None:  # 그 앞의 것은 첫 `retag` 가 모두 봄
        applied = now
        await _save(conn, now)
    if applied.fingerprint == now.fingerprint:
        return 0
    changed = sorted(_changed(applied.terms, now.terms).union(applied.changing))
    tally = Tally()
    async with retagging(conn, "dictionary_changed", now.fingerprint, tally) as count:
        if changed:
            await _save(conn, Applied("", applied.terms, changed))
            await _retag(conn, IndexDictionary.of(rows), changed, tally, count)
        async with conn.transaction():
            if tally.failed:  # 같은 판 때문에 주기마다 되풀이하지 않고 새벽에 맡김
                await look_again(conn)
            await _save(conn, now)
    log.info("바뀐 사전에 청크 %d개를 맞춤", tally.done, extra={"event": "dictionary.applied"})
    return tally.done


async def follow_dictionary(pool) -> int:
    """한 바퀴. 고쳐 쓴 청크 수. 도는 사이 사전이 또 바뀌면 마친 것으로 적지 않고 다음 바퀴가 이어서 함."""
    async with pool.acquire() as conn, advisory_lock(conn, RECONCILE_LOCK, WATCH_KEY) as owns_cycle:
        if not owns_cycle:
            return 0
        await conn.execute("SELECT set_config('lock_timeout', $1, false)", LOCK_TIMEOUT)  # 풀에 돌려줄 때 지워짐
        try:
            return await _follow(conn)
        except DictionaryChanged:
            return 0


async def watch_dictionary(pool) -> None:
    while True:
        await asyncio.sleep(PERIOD_S)
        try:
            await follow_dictionary(pool)
        except Exception as exc:  # noqa: BLE001
            log.warning("바뀐 사전에 청크를 맞추지 못함. 다음 바퀴에 다시 함",
                        extra={"event": "dictionary.follow_failed", "code": type(exc).__name__})
