"""설치가 어디까지 갔는지: `pipeline_checkpoint` 의 팩마다 한 줄과, 다 끝난 팩의 `data_sync_log` 한 줄.

`completed` 는 끝낸 단위의 수. 단위의 차례는 팩이 정하므로 수 하나면 이어서 넣을 자리를 앎.
"""
import hashlib
import json
from collections.abc import Sequence

from rag_pipeline.pack_database import InstallError
from rag_pipeline.pack_model import Pack

CHECKPOINT_PREFIX = "external-pack:"
CONTROL_READ = {
    ("pipeline_checkpoint", "SELECT"): ("pipeline_name", "last_processed_at", "metadata_json"),
    ("data_sync_log", "SELECT"): ("sync_kind", "source_key", "sync_version", "file_hash", "status", "changed_count"),
}
CONTROL_WRITE = {
    ("pipeline_checkpoint", "INSERT"): ("pipeline_name", "metadata_json"),
    ("pipeline_checkpoint", "UPDATE"): ("last_processed_at", "metadata_json"),
    ("data_sync_log", "INSERT"): ("sync_kind", "source_key", "sync_version", "file_hash", "changed_count", "status"),
}
CONTROL_PRIVILEGES = CONTROL_READ | CONTROL_WRITE


def checkpoint_name(pack: Pack) -> str:
    key = f"{pack.manifest.pack_id}\0{pack.manifest.version}".encode()
    return CHECKPOINT_PREFIX + hashlib.sha256(key).hexdigest()[:64 - len(CHECKPOINT_PREFIX)]


def initial_state(pack: Pack) -> dict:
    return {"pack_id": pack.manifest.pack_id, "version": pack.manifest.version, "kind": pack.manifest.kind,
            "sha256": pack.sha256, "status": "installing", "completed": 0, "changed_count": 0}


def _is_count(value) -> bool:
    return type(value) is int and value >= 0


def _completed(saved, units: Sequence[str]) -> int:
    """끝낸 수. 예전 법령 팩의 기록은 끝낸 단위의 이름을 차례로 적은 목록."""
    if isinstance(saved, list) and saved == list(units[:len(saved)]):
        return len(saved)
    if not _is_count(saved) or saved > len(units):
        raise InstallError("pack checkpoint and completed history disagree")
    return saved


def _check_state(state: dict, final: list, units: Sequence[str]) -> None:
    """상태 · 끝낸 수 · 바뀐 수가 설치 기록과 맞는지."""
    complete = state.get("status") == "complete"
    if state.get("status") not in ("installing", "complete") or not _is_count(state.get("changed_count")):
        raise InstallError("pack checkpoint and completed history disagree")
    logged = [("installed" if state["changed_count"] else "skipped", state["changed_count"], len(units))] if complete else []
    if [(r["status"], r["changed_count"], state["completed"]) for r in final] != logged:
        raise InstallError("pack checkpoint and completed history disagree")


async def get_checkpoint(conn, pack: Pack, units: Sequence[str]) -> dict | None:
    saved = await conn.fetchval("SELECT metadata_json FROM pipeline_checkpoint WHERE pipeline_name = $1", checkpoint_name(pack))
    rows = await conn.fetch("""
        SELECT file_hash, status, changed_count FROM data_sync_log
        WHERE sync_kind='pack_install' AND source_key=$1 AND sync_version=$2
    """, pack.manifest.pack_id, pack.manifest.version)
    if any(r["file_hash"] != pack.sha256 for r in rows):
        raise InstallError("pack ID and version already recorded with a different hash")
    final = [r for r in rows if r["status"] in ("installed", "skipped")]
    if not saved:
        if final:
            raise InstallError("completed pack history has no corresponding checkpoint")
        return None
    state = json.loads(saved)
    if not isinstance(state, dict):
        raise InstallError("invalid pack checkpoint")
    identity = (state.get("pack_id"), state.get("version"), state.get("kind"), state.get("sha256"))
    if identity != (pack.manifest.pack_id, pack.manifest.version, pack.manifest.kind, pack.sha256):
        raise InstallError("pack checkpoint has a different identity or hash")
    state["completed"] = _completed(state.get("completed"), units)
    _check_state(state, final, units)
    return state


async def create_checkpoint(conn, pack: Pack, state: dict) -> None:
    await conn.execute("INSERT INTO pipeline_checkpoint (pipeline_name, metadata_json) VALUES ($1, $2::jsonb)",
                       checkpoint_name(pack), json.dumps(state))


async def save_checkpoint(conn, pack: Pack, state: dict) -> None:
    await conn.execute("""
        UPDATE pipeline_checkpoint SET metadata_json=$2::jsonb, last_processed_at=now()
        WHERE pipeline_name=$1
    """, checkpoint_name(pack), json.dumps(state))


async def complete(conn, pack: Pack, state: dict) -> str:
    """설치 기록 한 줄과 상태를 한 트랜잭션에. 기록의 상태를 돌려줌."""
    status = "installed" if state["changed_count"] else "skipped"
    async with conn.transaction():
        await conn.execute("""
            INSERT INTO data_sync_log (sync_kind, source_key, sync_version, file_hash, changed_count, status)
            VALUES ('pack_install', $1, $2, $3, $4, $5)
        """, pack.manifest.pack_id, pack.manifest.version, pack.sha256, state["changed_count"], status)
        state["status"] = "complete"
        await save_checkpoint(conn, pack, state)
    return status


async def required_states(conn, pack: Pack) -> list[dict]:
    """이 팩보다 먼저 필요한 팩의 끝난 기록. 하나라도 설치 기록에 없으면 멈춤."""
    needed = pack.manifest.requires or []
    rows = await conn.fetch("""
        SELECT DISTINCT source_key FROM data_sync_log
        WHERE sync_kind='pack_install' AND status IN ('installed', 'skipped') AND source_key = ANY($1::text[])
    """, needed)
    if missing := sorted(set(needed) - {r["source_key"] for r in rows}):
        raise InstallError(f"install these packs first: {', '.join(missing)}")
    saved = await conn.fetch(f"""
        SELECT metadata_json FROM pipeline_checkpoint
        WHERE pipeline_name LIKE '{CHECKPOINT_PREFIX}%' AND metadata_json->>'pack_id' = ANY($1::text[])
    """, needed)
    return [json.loads(r["metadata_json"]) for r in saved]
