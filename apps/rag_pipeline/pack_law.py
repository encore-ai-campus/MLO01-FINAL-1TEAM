"""Add law versions and their chunks without replacing any stored version."""
import asyncio
import math

from rag_pipeline.embedding_slots import EMBED_BATCH, embedding_slot
from rag_pipeline.index_dictionary import INDEX_COLUMNS
from rag_pipeline.pack_database import InstallError, column_list, insert_rows
from rag_pipeline.pack_input import check_active_periods
from rag_shared.tokenize import tsv_source

LAW = ("law_version_id", "doc_code", "law_version", "title", "category", "source_org", "promulgated_date",
       "effective_from", "effective_to", "source_type", "raw_uri", "content_markdown", "status", "collected_at")
CHUNK = ("law_chunk_id", "law_version_id", "doc_code", "chunk_index", "section_path", "content")
PRIVILEGES = {("ontology_concept", "SELECT"): INDEX_COLUMNS,
              ("law_reference", "SELECT"): LAW, ("law_reference", "INSERT"): LAW,
              ("law_chunk", "SELECT"): CHUNK, ("law_chunk", "INSERT"): (*CHUNK, "tsv", "embedding")}


def _check_stored_law(stored: dict, fields: dict, stored_chunks: dict, chunks: dict) -> None:
    if stored != fields or stored_chunks != chunks:
        raise InstallError("law version or chunks conflict with stored content")


def _is_bad_vector(v) -> bool:
    if len(v) != 1024:
        return True
    return not all(map(math.isfinite, v)) or not any(v)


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


async def embed_law(conn, chunks, embedder, slots):
    result = []
    for start in range(0, len(chunks), EMBED_BATCH):
        batch = chunks[start:start + EMBED_BATCH]
        try:
            async with embedding_slot(conn, slots):
                vectors = await asyncio.to_thread(embedder.embed_passages, [r["embed_text"] for r in batch])
        except Exception:
            raise InstallError("law embedding failed") from None
        if len(vectors) != len(batch) or any(_is_bad_vector(v) for v in vectors):
            raise InstallError("law embedding response does not match the 1024-dimensional contract")
        result.extend(vectors)
    return result


async def write_law(conn, law, chunks, vectors):
    await insert_rows(conn, "law_reference", LAW, [law])
    await conn.executemany(f"""
        INSERT INTO law_chunk ({column_list(CHUNK)}, tsv, embedding)
        VALUES ($1, $2, $3, $4, $5, $6, to_tsvector('simple', $7), $8::halfvec)
    """, [(*(c[k] for k in CHUNK), tsv_source(law["title"], c["section_path"], c["content"]), str(v))
           for c, v in zip(chunks, vectors, strict=True)])
