"""Add law versions and their chunks without replacing any stored version."""
from rag_pipeline.index_dictionary import INDEX_COLUMNS
from rag_pipeline.law.store import CHUNK, LAW
from rag_pipeline.pack_database import InstallError, column_list
from rag_pipeline.pack_input import check_active_periods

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
