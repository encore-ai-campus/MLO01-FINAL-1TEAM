"""Add law versions and their chunks without replacing any stored version."""
from dataclasses import replace

from rag_pipeline.index_dictionary import INDEX_COLUMNS, lock_dictionary
from rag_pipeline.law.store import CHUNK, LAW, write_law
from rag_pipeline.pack_database import InstallError, column_list
from rag_pipeline.pack_kind import Kind, Run
from rag_pipeline.pack_law_input import check_active_periods
from rag_pipeline.pack_model import Pack

PRIVILEGES = {("ontology_concept", "SELECT"): INDEX_COLUMNS,
              ("law_reference", "SELECT"): LAW, ("law_reference", "INSERT"): LAW,
              ("law_chunk", "SELECT"): CHUNK, ("law_chunk", "INSERT"): (*CHUNK, "tsv", "embedding")}


def _check_stored_law(stored: dict, fields: dict, stored_chunks: dict, chunks: dict) -> None:
    if stored != fields or stored_chunks != chunks:
        raise InstallError("law version or chunks conflict with stored content")


async def pending_laws(conn, pack) -> list[dict]:
    many = await conn.fetch(f"""
        SELECT {column_list(LAW)} FROM law_reference
        WHERE doc_code = ANY($1::text[]) OR law_version_id = ANY($2::uuid[])
    """, list({r["doc_code"] for r in pack.laws}), list(pack.chunks))
    by_id = {r["law_version_id"]: dict(r) for r in many}
    by_key = {(r["doc_code"], r["law_version"]): r["law_version_id"] for r in many}
    incoming = [c for group in pack.chunks.values() for c in group]
    old_chunks = {}
    for c in await conn.fetch(f"""
        SELECT {column_list(CHUNK)} FROM law_chunk
        WHERE law_version_id = ANY($1::uuid[]) OR law_chunk_id = ANY($2::text[])
    """, list(pack.chunks), [c["law_chunk_id"] for c in incoming]):
        old_chunks.setdefault(c["law_version_id"], {})[c["law_chunk_id"]] = dict(c)
    # A chunk ID can also collide with a row attached to a different law version.
    all_ids = {key for group in old_chunks.values() for key in group}
    pending = []
    for law in pack.laws:
        vid = law["law_version_id"]
        identity = (law["doc_code"], law["law_version"])
        fields = {name: law[name] for name in LAW}
        chunks = {c["law_chunk_id"]: {k: c[k] for k in CHUNK} for c in pack.chunks[vid]}
        if by_key.get(identity, vid) != vid:
            raise InstallError("law identity already exists with a different UUID")
        if vid in by_id:
            _check_stored_law(by_id[vid], fields, old_chunks.get(vid, {}), chunks)
            continue
        if all_ids.intersection(chunks):
            raise InstallError("law chunk identifier already exists")
        pending.append(law)
    try:
        check_active_periods([*by_id.values(), *pending])
    except ValueError as exc:
        raise InstallError("overlapping active law periods in target") from exc
    return pending


def _units(pack: Pack) -> dict[str, dict]:
    return {str(law["law_version_id"]): law for law in pack.laws}


async def _check(run: Run) -> set[str]:
    async with run.conn.transaction():
        pending = {str(law["law_version_id"]) for law in await pending_laws(run.conn, run.pack)}
    if pending.intersection(list(_units(run.pack))[:run.state["completed"]]):
        raise InstallError("previously completed pack data is missing")
    return pending


async def _write(run: Run, law: dict, vectors) -> int:
    vid = law["law_version_id"]
    chunks = run.pack.chunks[vid]
    await lock_dictionary(run.conn)
    if not await pending_laws(run.conn, replace(run.pack, laws=(law,), chunks={vid: chunks})):
        return 0
    if not vectors:
        raise InstallError("law disappeared after preflight; rerun the same pack")
    await write_law(run.conn, law, chunks, vectors)
    return 1 + len(chunks)


KIND = Kind(units=_units, privileges=lambda pack: PRIVILEGES, check=_check,
            texts=lambda pack, law: [c["embed_text"] for c in pack.chunks[law["law_version_id"]]], write=_write)
