"""원본 저장소와 DB 를 견줌(16차 168 · 172줄): 밖에서 지워진 원본의 현행 문서를 내리고, 접수되지 않은 원본은 세어 알림(접수하지 않음, D8 2026-12-16 사용자).

    python -m rag_pipeline.original_reconcile     없는 원본과 그 문서를 어떻게 할지, 접수되지 않은 원본의 이름을 봄. 아무것도 바꾸지 않음

잘못 내리지 않는 것이 먼저임. 자리가 틀렸거나(끊긴 마운트 · 남의 폴더) 목록이 덜 온 것을 지운 것으로 보지 않게, 목록은 후보만 고르고
판마다 직접 물으며, 한꺼번에 많이 없으면 한 건도 내리지 않음. 여기서는 접수만 하고 내리는 일은 워커가 다시 본 뒤에 함(`worker_remove`).
"""
import asyncio
import json
import logging
import sys
import uuid
from collections.abc import Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass, replace

import asyncpg

from rag_pipeline.config import DEFAULT_RECONCILE_PERIOD_S, Config
from rag_pipeline.periodic import Failure, repeat
from rag_pipeline.reservation_locks import RECONCILE_LOCK, advisory_lock
from rag_pipeline.storage import OriginalStore, Removal, StorageError, StoredVersion, build_original_store, original_key, original_uri, storage_error_name
from rag_pipeline.storage.ports import DELETE_PROBE
from rag_pipeline.store_gone import MoveError, clear_returned
from rag_shared import logs, metrics
from rag_shared.policy_settings import read_policy
from rag_shared.policy_settings.original_reconcile import OriginalReconcilePolicy

log = logging.getLogger(__name__)
CHECKPOINT = "original-reconcile"  # 주기 사이의 기억. 지표(`worker_metrics`)도 여기서 읽음
FRESH_MINUTES = 10  # 놓은 지 이보다 짧은 원본은 접수되는 중일 수 있음(예약 대조와 같은 값, 16차 171줄)
GAP_PERIODS = 3  # 앞의 관찰이 이 주기보다 오래됐으면(워커가 쉬었음) 처음부터 다시 셈

# 현행 판의 원본이 접수돼 있고, 없다고 적거나 폐기한 것이 아니고, 도는 작업이 없는 문서. 데이터 팩의 문서는 접수가 없어 빠짐.
# 판 번호가 `null` 인 것(버전 관리를 껐던 동안)은 같은 이름을 덮어써 견줄 수 없음
TARGETS_SQL = """
SELECT d.doc_id, v.version_id, i.object_version_id, i.source_type, extract(epoch FROM i.created_at)::float8 AS accepted_at,
       -- 이 판의 지움을 이미 접수한 때. 실패로 끝난 것은 다시 함
       (SELECT extract(epoch FROM max(g.created_at))::float8 FROM document_intake g
        WHERE g.kind = 'delete' AND g.doc_lineage_key = d.doc_id AND g.created_at > v.created_at
          AND (SELECT r.outcome FROM pipeline_job_result r WHERE r.intake_id = g.intake_id ORDER BY r.finished_at DESC LIMIT 1) IS DISTINCT FROM 'failed') AS taken_at
FROM document d JOIN document_version v ON v.version_id = d.current_version_id
JOIN document_intake i ON i.intake_id = v.source_intake_id AND i.kind = 'ingest'
WHERE i.object_version_id <> 'null' AND i.original_gone_at IS NULL AND v.pii_purged_at IS NULL
  AND NOT EXISTS (SELECT FROM pipeline_job j WHERE j.doc_lineage_key = d.doc_id)
ORDER BY d.doc_id
"""
LATELY_SQL = """
SELECT (SELECT count(*) FROM pipeline_job_result WHERE job_type = 'delete' AND outcome = 'done' AND finished_at > now() - interval '24 hours')
     + (SELECT count(*) FROM pipeline_job WHERE job_type = 'delete')
"""
UNKNOWN_SQL = """
SELECT o.name, o.version FROM unnest($1::text[], $2::text[]) AS o(name, version)
WHERE NOT EXISTS (SELECT FROM document_intake i WHERE i.kind = 'ingest' AND i.doc_lineage_key || '.md' = o.name AND i.object_version_id = o.version)
  AND NOT EXISTS (SELECT FROM pipeline_job j WHERE j.doc_lineage_key || '.md' = o.name)
ORDER BY 1
"""
MARKED_SQL = "SELECT doc_lineage_key, object_version_id FROM document_intake WHERE kind = 'ingest' AND original_gone_at IS NOT NULL AND object_version_id IS NOT NULL"
NOW_SQL = "SELECT extract(epoch FROM now())::float8"
MEMORY_SQL = "SELECT metadata_json::text FROM pipeline_checkpoint WHERE pipeline_name = $1"
REMEMBER_SQL = """
INSERT INTO pipeline_checkpoint (pipeline_name, metadata_json) VALUES ($1, $2::jsonb)
ON CONFLICT (pipeline_name) DO UPDATE SET metadata_json = EXCLUDED.metadata_json, last_processed_at = now()
"""
STILL_SQL = """
SELECT current_version_id = $2 AND NOT EXISTS (SELECT FROM pipeline_job j WHERE j.doc_lineage_key = $1) FROM document WHERE doc_id = $1 FOR UPDATE
"""
INTAKE_SQL = """
INSERT INTO document_intake (kind, via, doc_lineage_key, source_type, object_uri, object_version_id, trace_id)
VALUES ('delete', 'reconcile', $1, $2, $3, $4, $5)
ON CONFLICT (object_uri, object_version_id, kind) DO NOTHING RETURNING intake_id
"""
TAKEN_INTAKE_SQL = "SELECT intake_id FROM document_intake WHERE kind = 'delete' AND object_uri = $1 AND object_version_id = $2"
JOB_SQL = """
INSERT INTO pipeline_job (job_type, job_status, intake_id, doc_lineage_key, doc_id, target_version_id, trace_id)
VALUES ('delete', 'pending', $1, $2, $2, $3, $4)
"""
CAN_CLOSE_SQL = "SELECT prosrc LIKE '%''original_removed''%' FROM pg_proc WHERE oid = 'public.v21_guard_audit_action()'::regprocedure"


@dataclass(frozen=True)
class Missing:
    """원본이 저장소에 없는 현행 문서."""
    doc_id: str
    version_id: uuid.UUID
    original: str  # 원본의 판 ID
    source_type: str
    marker: str | None  # 삭제 표시의 판 ID
    is_ahead: bool = False  # 저장소의 가장 새 파일보다 나중에 접수됨: 지운 것보다 저장소가 옛것(백업 · 옛 자리)일 때가 많음
    taken_at: float | None = None  # 이 판의 지움을 앞서 접수한 때. 관리자가 되살린 문서


@dataclass(frozen=True)
class Survey:
    """저장소와 DB 를 한 번 견준 것."""
    now: float  # DB 의 시계(epoch 초). 워커마다 시계가 어긋나도 같음
    compared: int
    missing: tuple[Missing, ...]
    unsure: int  # 목록에는 없는데 직접 물으면 있는 판: 목록이 덜 온 것
    unknown: tuple[str, ...]  # 접수되지 않은 원본의 이름
    returned: tuple[tuple[str, str], ...]  # 없다고 적었는데 다시 있는 (문서, 판 ID)
    lately: int  # 지난 24시간에 저절로 내린 수(내리는 중인 것 포함)
    alive: tuple[str, ...] = ()  # 지움을 접수한 적이 있는데 원본이 있는 문서


@dataclass(frozen=True)
class Verdict:
    close: tuple[Missing, ...]
    held: tuple[Missing, ...]  # 없지만 내리지 않고 사람을 기다리는 것
    since: dict[str, list]  # 문서 → [판 ID, 처음 없다고 본 때, 마지막으로 본 때]. 흔적 없이 없는 것만


@dataclass(frozen=True)
class Memory:
    """주기 사이의 기억."""
    since: Mapping[str, list]
    alive: Mapping[str, float]  # 내린 적이 있는 문서 → 그 뒤 원본이 있는 것을 마지막으로 본 때
    counts: Mapping[str, int]  # 지난 주기에 알린 수

    @classmethod
    async def read(cls, conn) -> "Memory":
        kept = json.loads(await conn.fetchval(MEMORY_SQL, CHECKPOINT) or "{}")
        return cls(kept.get("since", {}), kept.get("alive", {}), {name: kept.get(name, 0) for name in ("held", "unregistered", "unsure")})

    def new_only(self, seen: Survey) -> Survey:
        """되살린 문서의 원본은, 다시 있는 것을 본 뒤에 없어져야 새로 지운 것. 그 전에는 남은 표시나 덮인 판이 마저 지워진 것이라 관리자가 정한 대로 둠."""
        return replace(seen, missing=tuple(m for m in seen.missing if m.taken_at is None or self.alive.get(m.doc_id, 0) > m.taken_at))

    def alive_after(self, seen: Survey) -> dict[str, float]:
        now = {doc_id: seen.now for doc_id in (*seen.alive, *(doc_id for doc_id, _ in seen.returned))}
        return {m.doc_id: self.alive[m.doc_id] for m in seen.missing if m.doc_id in self.alive} | now


# --- 견주기 -------------------------------------------------------------------------------------------------------

async def survey(conn, store: OriginalStore, *, timeout_s: float, list_timeout_s: float) -> Survey:
    """DB 를 먼저 읽고 목록을 읽음: 그 사이 올라온 판은 DB 에 없어 지운 것으로 보이지 않음. 자리는 목록의 앞과 뒤에 확인하고, 하나라도 실패하면 예외."""
    await _ask(timeout_s, store.check)
    now, targets = await conn.fetchval(NOW_SQL), await conn.fetch(TARGETS_SQL)
    listed = await _ask(list_timeout_s, lambda: list(store.live()))
    await _ask(timeout_s, store.check)
    here = {(version.key, version.version_id) for version in listed}
    newest = max((version.modified.timestamp() for version in listed), default=0.0)
    missing, alive, unsure = [], [], 0
    for row in targets:
        doc_id, original = row["doc_id"], row["object_version_id"]
        removal: Removal | None = None
        if (original_key(doc_id), original) not in here:
            removal = await _ask(timeout_s, store.removed, doc_id, original)
            unsure += removal is None
        if removal is not None:
            missing.append(Missing(doc_id, row["version_id"], original, row["source_type"], removal.marker, row["accepted_at"] > newest, row["taken_at"]))
        elif row["taken_at"] is not None:
            alive.append(doc_id)
    marked = await conn.fetch(MARKED_SQL)
    return Survey(now, len(targets), tuple(missing), unsure, await _unknown(conn, listed, now),
                  tuple((doc_id, version) for doc_id, version in marked if (original_key(doc_id), version) in here), await conn.fetchval(LATELY_SQL), tuple(alive))


async def _ask(limit_s: float, call, *args):
    async with asyncio.timeout(limit_s):
        return await asyncio.to_thread(call, *args)


async def _unknown(conn, listed: Sequence[StoredVersion], now: float) -> tuple[str, ...]:
    """이름마다 가장 새 판만. 목록을 읽은 뒤에 DB 를 다시 읽어, 방금 접수된 것을 모르는 원본으로 세지 않음."""
    newest: dict[str, StoredVersion] = {}
    for version in listed:
        if version.key not in newest or version.modified > newest[version.key].modified:
            newest[version.key] = version
    settled = [v for v in newest.values() if v.key != DELETE_PROBE and now - v.modified.timestamp() >= FRESH_MINUTES * 60]
    rows = await conn.fetch(UNKNOWN_SQL, [v.key for v in settled], [v.version_id for v in settled])
    return tuple(row["name"] for row in rows)


def judge(seen: Survey, before: Mapping[str, list], policy: OriginalReconcilePolicy, gap_s: float) -> Verdict:
    """무엇을 내릴지. 표시가 있으면 바로, 없으면 정한 시간 동안 온전한 주기마다 계속 없을 때.
    하루에 저절로 내리는 수를 넘거나 견준 문서의 절반 이상이 없으면 하나도 내리지 않음(끌 수 없음): 지운 것보다 자리가 틀린 것일 때가 많음."""
    since, traceless = dict(before), [m for m in seen.missing if m.marker is None]
    ahead = tuple(m for m in traceless if m.is_ahead)
    if not seen.unsure:  # 목록이 덜 온 주기의 흔적 없는 사라짐은 세지 않음
        since = {m.doc_id: _sighting(m, before.get(m.doc_id), seen.now, gap_s) for m in traceless if not m.is_ahead}
    waited = set() if seen.unsure else {doc_id for doc_id, (_, first, _) in since.items() if seen.now - first >= policy.confirm_minutes * 60}
    ripe = tuple(m for m in seen.missing if m.marker is not None or m.doc_id in waited)
    if len(seen.missing) + seen.lately > policy.max_removed or 2 * len(seen.missing) >= max(seen.compared, 1):
        return Verdict((), seen.missing, since)
    return Verdict(ripe, ahead, since) if policy.close_removed else Verdict((), (*ripe, *ahead), since)


def _sighting(missing: Missing, before: list | None, now: float, gap_s: float) -> list:
    is_same = before is not None and before[0] == missing.original
    follows = is_same and now - before[2] <= gap_s
    return [missing.original, before[1] if follows else now, now]


# --- 접수 ---------------------------------------------------------------------------------------------------------

def _gone_version(missing: Missing, since: Mapping[str, list]) -> str:
    """접수 원장의 판 번호(128자). 표시가 없으면 처음 없다고 본 때를 넣어, 되돌아왔다 다시 없어진 것이 새 지움이 되게 함."""
    if missing.marker is not None:
        return missing.marker
    return f"gone@{int(since[missing.doc_id][1])}@{uuid.uuid5(uuid.NAMESPACE_URL, missing.original).hex}"


async def accept_removal(conn, missing: Missing, gone_version: str) -> bool:
    """지움 하나를 접수하고 작업을 넣음. 그 사이 현행이 바뀌었거나 작업이 생겼으면 하지 않음."""
    trace_id = f"reconcile-{uuid.uuid4().hex}"  # 16차 116줄
    async with conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock(5, hashtext($1))", missing.doc_id)
        if not await conn.fetchval(STILL_SQL, missing.doc_id, missing.version_id):
            return False
        uri = original_uri(missing.doc_id)
        intake_id = await conn.fetchval(INTAKE_SQL, missing.doc_id, missing.source_type, uri, gone_version, trace_id)
        intake_id = intake_id or await conn.fetchval(TAKEN_INTAKE_SQL, uri, gone_version)  # 앞의 작업이 실패로 끝난 지움
        await conn.execute(JOB_SQL, intake_id, missing.doc_id, missing.version_id, trace_id)
    return True


async def reconcile_originals(pool, store: OriginalStore, *, timeout_s: float, period_s: float) -> None:
    """한 바퀴. 끝까지 견준 주기에만 기억을 고침."""
    cycle = f"reconcile-{uuid.uuid4().hex}"
    async with pool.acquire() as conn, advisory_lock(conn, RECONCILE_LOCK, "originals") as held:
        if not held:
            return
        await read_policy(conn, "original_reconcile")
        seen = await survey(conn, store, timeout_s=timeout_s, list_timeout_s=max(period_s, timeout_s))
        policy = await read_policy(conn, "original_reconcile")
        memory = await Memory.read(conn)
        verdict = judge(memory.new_only(seen), memory.since, policy, GAP_PERIODS * period_s)
        close = verdict.close if await conn.fetchval(CAN_CLOSE_SQL) else ()  # 증분 20261231_06 전의 DB 는 내린 기록을 받지 않음
        taken = [await accept_removal(conn, missing, _gone_version(missing, verdict.since)) for missing in close]
        counts = {"held": len(verdict.held), "unregistered": len(seen.unknown), "unsure": seen.unsure}
        await conn.execute(REMEMBER_SQL, CHECKPOINT, json.dumps({"since": verdict.since, "alive": memory.alive_after(seen), **counts}))
        await _forget_returned(conn, store, seen.returned, cycle)
    metrics.reconcile_found("original_removed", sum(taken))
    news = {name: count for name, count in counts.items() if count != memory.counts[name]}  # 같은 수를 5분마다 되풀이해 알리지 않음. 지금 수는 지표에
    _tell({"removed": sum(taken), **news}, cycle)


async def _forget_returned(conn, store: OriginalStore, returned: Sequence[tuple[str, str]], cycle: str) -> None:
    """없다고 적었는데 다시 있는 원본의 표시를 지움. 그대로 두면 다시 지워져도 알아채지 못하고 저장소를 옮길 때 멈춤."""
    cleared = 0
    for original in returned:  # 하나가 틀려도 나머지는 지움
        try:
            cleared += await clear_returned(conn, store, [original])
        except (MoveError, StorageError) as exc:
            log.warning("다시 있는 원본의 표시를 지우지 못함", extra={"event": "original.return_failed", "trace_id": cycle, "code": storage_error_name(exc)})
    if cleared:
        log.warning("없다고 적은 원본 %d개가 다시 있어 표시를 지움", cleared, extra={"event": "original.returned", "trace_id": cycle})


TOLD = {
    "removed": "밖에서 지워진 원본 %d개의 문서를 내리기로 함",
    "held": "원본이 없는 문서 %d개를 내리지 않고 잡아 둠: 저장소의 자리를 먼저 볼 것(python -m rag_pipeline.original_reconcile)",
    "unregistered": "접수되지 않은 원본 %d개가 저장소에 있음",
    "unsure": "목록에 없는데 직접 물으면 있는 원본 %d개: 목록이 덜 와서 흔적 없이 없어진 것은 세지 않음",
}


def _tell(counts: Mapping[str, int], cycle: str) -> None:
    for name, count in counts.items():
        if count:
            log.warning(TOLD[name], count, extra={"event": f"original.{name}", "trace_id": cycle})


async def watch_originals(pool, store: OriginalStore, *, period_s: float, timeout_s: float) -> None:
    """실패하면 이번 주기를 버림(자리가 안 보임 · 설정을 읽을 수 없음). 문서는 그대로."""
    await repeat(period_s, lambda: reconcile_originals(pool, store, timeout_s=timeout_s, period_s=period_s),
                 Failure(log, "원본 대조 주기를 완료하지 못했습니다", "original.cycle_failed"))


# --- 목록을 보는 명령 ----------------------------------------------------------------------------------------------

def _lines(seen: Survey, verdict: Verdict, is_closing: bool) -> list[str]:
    fate = dict.fromkeys(verdict.close, "다음 주기에 내림") | dict.fromkeys(verdict.held, "잡아 둠")
    lines = [f"{m.doc_id} {m.original}: {'삭제 표시가 있음' if m.marker else '흔적 없이 없음'}, {fate.get(m, '정한 시간이 될 때까지 기다림')}" for m in seen.missing]
    if verdict.held and not is_closing:
        lines.append("설정 original_reconcile 의 close_removed 가 꺼져 있어 내리지 않습니다. 위 수가 설명되면 켭니다")
    elif verdict.held:
        lines.append("잡아 둔 문서는 저절로 내려가지 않습니다. 저장소의 자리가 틀렸으면 자리를 고치고, 정말 지운 것이면 관리 화면에서 급히 내리거나"
                     " 설정 original_reconcile 의 max_removed 를 올립니다(견준 문서의 절반 이상이거나, 원본이 저장소의 가장 새 파일보다 나중에 접수된 것이면 올려도 내리지 않음)")
    lines += [f"접수되지 않은 원본: {name}" for name in seen.unknown]
    return [*lines, f"견준 문서 {seen.compared}개, 원본이 없는 문서 {len(seen.missing)}개, 접수되지 않은 원본 {len(seen.unknown)}개"]


async def main() -> int:
    logs.setup("rag_pipeline_original_reconcile")
    cfg = Config.from_env()
    conn = await asyncpg.connect(cfg.database_url, server_settings={"default_transaction_read_only": "on"})
    try:
        with closing(build_original_store(cfg)) as store:
            seen = await survey(conn, store, timeout_s=cfg.s3_io_timeout_s, list_timeout_s=DEFAULT_RECONCILE_PERIOD_S)
        memory, policy = await Memory.read(conn), await read_policy(conn, "original_reconcile")
        seen = memory.new_only(seen)
        verdict = judge(seen, memory.since, policy, GAP_PERIODS * cfg.reconcile_period_s)
    except (StorageError, RuntimeError, TimeoutError, ValueError) as exc:
        print(f"견주지 못함: {str(exc) or type(exc).__name__}", file=sys.stderr)
        return 1
    finally:
        await conn.close()
    print("\n".join(_lines(seen, verdict, policy.close_removed)))
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
