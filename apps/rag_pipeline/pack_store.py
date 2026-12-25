"""Install a verified pack into the explicit v2.3 target, retaining unit checkpoints."""
import hashlib
import json
import math
import os
from dataclasses import replace
from urllib.parse import unquote, urlsplit

import asyncpg

from rag_pipeline.index_dictionary import lock_dictionary
from rag_pipeline.law.store import embed_law, write_law
from rag_pipeline.pack_database import InstallError, check_permissions
from rag_pipeline.pack_law import PRIVILEGES as LAW_PRIVILEGES
from rag_pipeline.pack_law import pending_laws
from rag_pipeline.pack_vectors import MIN_COSINE, lowest_cosine, vector_text
from rag_pipeline.reservation_locks import RECONCILE_LOCK, advisory_lock
from rag_shared.embedding import OpenAIEmbeddingClient

DEFAULT_PACK_EMBED_TIMEOUT_S = 30.0
DEFAULT_PACK_DB_TIMEOUT_S = 5.0
INSTALL_KEY = "external-pack-install"
CHECKPOINT_PREFIX = "external-pack:"
CONTROL_READ = {
    ("pipeline_checkpoint", "SELECT"): ("pipeline_name", "metadata_json"),
    ("data_sync_log", "SELECT"): ("sync_kind", "source_key", "sync_version", "file_hash", "status", "changed_count"),
}
CONTROL_WRITE = {
    ("pipeline_checkpoint", "INSERT"): ("pipeline_name", "metadata_json"),
    ("pipeline_checkpoint", "UPDATE"): ("last_processed_at", "metadata_json"),
    ("data_sync_log", "INSERT"): ("sync_kind", "source_key", "sync_version", "file_hash", "changed_count", "status"),
}
CONTROL_PRIVILEGES = CONTROL_READ | CONTROL_WRITE


def checkpoint_name(pack) -> str:
    key = f"{pack.manifest.pack_id}\0{pack.manifest.version}".encode()
    return CHECKPOINT_PREFIX + hashlib.sha256(key).hexdigest()[:64 - len(CHECKPOINT_PREFIX)]


async def get_checkpoint(conn, pack, name):
    saved = await conn.fetchval("SELECT metadata_json FROM pipeline_checkpoint WHERE pipeline_name = $1", name)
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
    completed = state.get("completed")
    units = {"ontology"} if pack.manifest.kind == "ontology" else {str(r["law_version_id"]) for r in pack.laws}
    if (state.get("status") not in ("installing", "complete") or not isinstance(completed, list)
            or any(not isinstance(unit, str) or unit not in units for unit in completed)
            or len(set(completed)) != len(completed) or type(state.get("changed_count")) is not int
            or state["changed_count"] < 0 or len(final) != int(state["status"] == "complete")
            or (state["status"] == "complete" and set(completed) != units)):
        raise InstallError("pack checkpoint and completed history disagree")
    if final:
        status = "installed" if state["changed_count"] else "skipped"
        if (final[0]["status"], final[0]["changed_count"]) != (status, state["changed_count"]):
            raise InstallError("pack checkpoint and completed history disagree")
    return state


async def save_checkpoint(conn, name, state) -> None:
    await conn.execute("""
        UPDATE pipeline_checkpoint SET metadata_json=$2::jsonb, last_processed_at=now()
        WHERE pipeline_name=$1
    """, name, json.dumps(state))


def initial_state(pack):
    meta = {"pack_id": pack.manifest.pack_id, "version": pack.manifest.version, "kind": pack.manifest.kind,
            "sha256": pack.sha256, "status": "installing", "completed": [], "changed_count": 0}
    if pack.dictionary_sha256 is not None:
        meta.update(dictionary_version=pack.concepts[0]["dict_version"], dictionary_sha256=pack.dictionary_sha256)
    return meta


async def _choose_vectors(conn, pack, pending, embedder, slots) -> tuple[bool, str]:
    """(팩의 벡터를 쓰는지, 결과에 적을 말). 임베딩 서버가 있으면 몇 개를 견줘 다른 모델의 값이면 모두 새로 계산."""
    if pack.vectors is None:
        return False, "computed"
    if embedder is None:
        return True, "pack (not compared: no embedding server)"
    chunks = [(c["law_chunk_id"], c["embed_text"]) for law in pending for c in pack.chunks[law["law_version_id"]]]
    try:
        lowest = await lowest_cosine(conn, pack.vectors, chunks, embedder, slots)
    except Exception as e:
        raise InstallError(f"embedding server failed while comparing pack vectors ({type(e).__name__})") from None
    if lowest < MIN_COSINE:
        return False, f"computed (pack vectors differ from this embedding server: cosine {lowest:.3f})"
    return True, "pack"


async def apply_pack(conn, pack, target: str, *, embedder_factory=None, slots=1) -> dict:
    who = await conn.fetchrow("SELECT current_database() AS db, session_user AS login, current_user AS effective")
    if (who["db"], who["login"], who["effective"]) != (target, "rag_pipeline", "rag_pipeline"):
        raise InstallError("database and both PostgreSQL role identities must match the explicit pack target")
    ontology = pack.manifest.kind == "ontology"
    if ontology:
        from rag_pipeline.pack_ontology import PRIVILEGES, pending_concepts, retag_ontology, write_ontology
    else:
        PRIVILEGES = LAW_PRIVILEGES
    name = checkpoint_name(pack)
    async with advisory_lock(conn, RECONCILE_LOCK, INSTALL_KEY, wait=True):
        await check_permissions(conn, CONTROL_READ)
        state = await get_checkpoint(conn, pack, name)
        if state and state["status"] == "complete":
            return {"status": "skipped", "changed_count": 0, "sha256": pack.sha256}
        # Permissions and all conflicts are checked before the reservation writes any rows.
        await check_permissions(conn, CONTROL_WRITE | PRIVILEGES)
        async with conn.transaction():
            if ontology:
                await lock_dictionary(conn, shared=False)
                pending = await pending_concepts(conn, pack)
                await retag_ontology(conn, pending, preview=True)
            else:
                pending = await pending_laws(conn, pack)
        unit = (lambda _row: "ontology") if ontology else (lambda row: str(row["law_version_id"]))
        if state and any(unit(row) in state["completed"] for row in pending):
            raise InstallError("previously completed pack data is missing")
        if pending and not ontology:
            slots = int(slots)
            if slots < 1:
                raise InstallError("RAG_PACK_EMBED_SLOTS must be positive")
        embedder = embedder_factory() if pending and not ontology and embedder_factory else None
        if pending and not ontology and embedder is None and pack.vectors is None:
            raise InstallError("embedding settings required for new law versions")
        packed, how = await _choose_vectors(conn, pack, pending, embedder, slots) if pending and not ontology else (False, None)
        if not state:
            state = initial_state(pack)
            await conn.execute("INSERT INTO pipeline_checkpoint (pipeline_name, metadata_json) VALUES ($1, $2::jsonb)",
                               name, json.dumps(state))
        if ontology and "ontology" not in state["completed"]:
            async with conn.transaction():
                await lock_dictionary(conn, shared=False)
                new = await pending_concepts(conn, pack)
                if new:
                    state["retagged_chunks"], state["retagged_law_chunks"] = await write_ontology(conn, new)
                state["changed_count"] += len(new)
                state["completed"].append("ontology")
                await save_checkpoint(conn, name, state)
        if not ontology:
            pending_ids = {law["law_version_id"] for law in pending}
            for law in pack.laws:
                vid = law["law_version_id"]
                if str(vid) in state["completed"]:
                    continue
                chunks = pack.chunks[vid]
                vectors = None
                if vid in pending_ids:
                    vectors = ([vector_text(pack.vectors[c["law_chunk_id"]]) for c in chunks] if packed
                               else await embed_law(conn, chunks, embedder, slots))
                async with conn.transaction():
                    await lock_dictionary(conn)
                    if await pending_laws(conn, replace(pack, laws=(law,), chunks={vid: chunks})):
                        if vectors is None:
                            raise InstallError("law disappeared after preflight; rerun the same pack")
                        await write_law(conn, law, chunks, vectors)
                        state["changed_count"] += 1 + len(chunks)
                    state["completed"].append(str(vid))
                    await save_checkpoint(conn, name, state)

        status = "installed" if state["changed_count"] else "skipped"
        async with conn.transaction():
            await conn.execute("""
                INSERT INTO data_sync_log (sync_kind, source_key, sync_version, file_hash, changed_count, status)
                VALUES ('pack_install', $1, $2, $3, $4, $5)
            """, pack.manifest.pack_id, pack.manifest.version, pack.sha256, state["changed_count"], status)
            state["status"] = "complete"
            await save_checkpoint(conn, name, state)
        return {"status": status, "changed_count": state["changed_count"], "sha256": pack.sha256,
                **({"vectors": how} if how else {}),
                **{k: state[k] for k in ("retagged_chunks", "retagged_law_chunks") if k in state}}


def _positive_float_env(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = float(raw)
        if not 0 < value < math.inf:
            raise ValueError
    except ValueError:
        raise InstallError(f"{name} must be a positive finite number") from None
    return value


def _embedding_from_env(tokenizer, cap):
    url = os.environ.get("RAG_PACK_EMBED_BASE_URL", "")
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise InstallError("explicit RAG_PACK_EMBED_BASE_URL required")
    timeout_s = _positive_float_env("RAG_PACK_EMBED_TIMEOUT_S", DEFAULT_PACK_EMBED_TIMEOUT_S)
    return OpenAIEmbeddingClient(url, os.environ.get("RAG_PACK_EMBED_MODEL", "nlpai-lab/KURE-v3"), timeout_s,
                                 os.environ.get("RAG_PACK_EMBED_API_KEY") or "unused", tokenizer=tokenizer,
                                 max_tokens=cap)


async def apply_from_env(pack, tokenizer, cap):
    dsn = os.environ.get("RAG_PACK_DATABASE_URL", "")
    target = os.environ.get("RAG_PACK_TARGET_DATABASE", "")
    parsed = urlsplit(dsn)
    if (not target or parsed.scheme not in ("postgres", "postgresql") or not parsed.hostname
            or parsed.username != "rag_pipeline" or unquote(parsed.path) != f"/{target}"):
        raise InstallError("explicit PostgreSQL URL for rag_pipeline and the named pack target are required")
    db_timeout_s = _positive_float_env("RAG_PACK_DB_TIMEOUT_S", DEFAULT_PACK_DB_TIMEOUT_S)
    conn = await asyncpg.connect(dsn, timeout=db_timeout_s,
                                 server_settings={"search_path": "pg_catalog,public", "timezone": "Asia/Seoul"})
    try:
        needs_server = pack.vectors is None or os.environ.get("RAG_PACK_EMBED_BASE_URL")
        return await apply_pack(conn, pack, target, slots=os.environ.get("RAG_PACK_EMBED_SLOTS", "1"),
                                embedder_factory=(lambda: _embedding_from_env(tokenizer, cap)) if needs_server else None)
    finally:
        await conn.close()
