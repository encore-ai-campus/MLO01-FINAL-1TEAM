"""법령 판의 DB 읽고 쓰기: 임베딩 · 행 넣기(팩 설치와 동기화가 같이 씀), 켜짐과 기간, 옛 번호의 줄 끄기.

쓰는 판은 모두 `active` 이고 `repealed` 는 쓰지 않는 줄을 끄는 데만 씀. 어떤 줄을 켤지는 `versions.py` 가 정함.
"""
import asyncio
import math
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import date, timedelta

from rag_pipeline.embedding_slots import EMBED_BATCH, embedding_slot
from rag_pipeline.index_dictionary import IndexDictionary
from rag_pipeline.law.ports import Entry
from rag_pipeline.law.versions import Slot, Stored
from rag_pipeline.pack_database import InstallError, column_list, insert_rows
from rag_pipeline.retag_chunks import look_again, retag_one
from rag_shared.embed_check import EmbeddingModelMismatch
from rag_shared.embedding import embed_text
from rag_shared.laws import DOC_CODE, NUMBERED_SQL, OLD_PART, RULE, parse_name, split_articles
from rag_shared.tokenize import tsv_source

LAW = ("law_version_id", "doc_code", "law_version", "title", "category", "source_org", "promulgated_date",
       "effective_from", "effective_to", "source_type", "raw_uri", "content_markdown", "status", "collected_at")
INSTALLING = """EXISTS (SELECT FROM pipeline_checkpoint WHERE pipeline_name LIKE 'external-pack:%'
                          AND metadata_json->>'kind' = 'law' AND metadata_json->>'status' = 'installing')"""
CHUNK = ("law_chunk_id", "law_version_id", "doc_code", "chunk_index", "section_path", "content")


class LawEmbeddingError(InstallError):
    """임베딩 서버가 답하지 않았거나 계약과 다른 답을 줌."""


def _is_bad_vector(v) -> bool:
    if len(v) != 1024:
        return True
    return not all(map(math.isfinite, v)) or not any(v)


async def embed_law(conn, chunks, embedder, slots):
    result = []
    for start in range(0, len(chunks), EMBED_BATCH):
        batch = chunks[start:start + EMBED_BATCH]
        try:
            async with embedding_slot(conn, slots):
                vectors = await asyncio.to_thread(embedder.embed_passages, [r["embed_text"] for r in batch])
        except EmbeddingModelMismatch:
            raise
        except Exception:
            raise LawEmbeddingError("law embedding failed") from None
        if len(vectors) != len(batch) or any(_is_bad_vector(v) for v in vectors):
            raise LawEmbeddingError("law embedding response does not match the 1024-dimensional contract")
        result.extend(vectors)
    return result


async def write_law(conn, law, chunks, vectors):
    """판 하나와 그 청크를 넣음. 부르는 쪽이 같은 트랜잭션에서 사전을 먼저 잠금(`lock_dictionary`)."""
    dictionary = await IndexDictionary.load(conn)
    await insert_rows(conn, "law_reference", LAW, [law])
    await conn.executemany(f"""
        INSERT INTO law_chunk ({column_list(CHUNK)}, tsv, embedding)
        VALUES ($1, $2, $3, $4, $5, $6, to_tsvector('simple', $7), $8::halfvec)
    """, [(*(c[k] for k in CHUNK), tsv_source(law["title"], c["section_path"], c["content"]), str(v))
           for c, v in zip(chunks, vectors, strict=True)])
    await look_again(conn, dictionary.fingerprint)


# ---- 저장된 줄

async def law_pack_installing(conn) -> bool:
    return await conn.fetchval(f"SELECT {INSTALLING}")


async def numbered_laws(conn) -> list[str]:
    """바뀌지 않는 번호로 들어 있는 법. 꺼진 줄만 있는 법(회사가 뺐던 법)도."""
    rows = await conn.fetch("SELECT DISTINCT doc_code FROM law_reference WHERE doc_code ~ $1", NUMBERED_SQL)
    return [r["doc_code"].removeprefix(DOC_CODE) for r in rows]


async def turned_off_laws(conn) -> list[str]:
    """번호가 있는 법 가운데 모두 꺼진 법: 회사가 뺀 법."""
    rows = await conn.fetch("SELECT doc_code FROM law_reference WHERE doc_code ~ $1 GROUP BY 1 HAVING NOT bool_or(status = 'active')", NUMBERED_SQL)
    return [r["doc_code"].removeprefix(DOC_CODE) for r in rows]


async def turn_off(conn, doc_codes: Sequence[str]) -> int:
    return len(await conn.fetch("UPDATE law_reference SET status = 'repealed' WHERE doc_code = ANY($1::text[]) AND status = 'active' RETURNING 1",
                                doc_codes))


async def stored_versions(conn, doc_code: str) -> list[Stored]:
    """시행일 · 일련번호 · 몇 번째 글 순. 판 이름의 글자 순이면 `.10` 이 `.2` 앞에 옴."""
    rows = await conn.fetch("""
        SELECT law_version_id, law_version, promulgated_date, status, effective_to,
               encode(sha256(convert_to(content_markdown, 'UTF8')), 'hex') AS digest,
               EXISTS (SELECT FROM law_chunk c WHERE c.law_version_id = r.law_version_id) AS searchable
        FROM law_reference r WHERE doc_code = $1
    """, doc_code)
    found = []
    for r in rows:
        effective, serial, revision = parse_name(r["law_version"])
        found.append(Stored(r["law_version_id"], Entry(effective, r["promulgated_date"] or effective, serial), revision, r["status"] == "active",
                            r["effective_to"], r["digest"], r["searchable"]))
    return sorted(found, key=lambda s: (s.entry.key, s.revision))


async def stored_text(conn, row: Stored) -> str:
    return await conn.fetchval("SELECT content_markdown FROM law_reference WHERE law_version_id = $1", row.law_version_id)


async def switch_versions(conn, slots: Sequence[Slot], rows: Sequence[Stored]) -> int:
    """있는 줄의 켜짐과 끝을 맞춤. 다른 줄만 쓰고 그 수를 돌려줌. 밀려난 줄은 끝을 시작 하루 전으로 적어 회사가 뺀 줄(`turn_off`, 끝을
    그대로 둠)과 구별되게 함(`versions.last_used`). 다시 켠 판은 꺼져 있는 동안 밤 재표시가 건너뛰었으므로 지금 사전으로
    다시 표시함(부르는 쪽이 사전을 먼저 잠금)."""
    wanted = {s.stored.law_version_id: s.end for s in slots if s.stored}
    changes = [(r.law_version_id, "active", wanted[r.law_version_id]) for r in rows
               if r.law_version_id in wanted and (r.on, r.end) != (True, wanted[r.law_version_id])]
    replaced = [(r, r.entry.effective - timedelta(days=1)) for r in rows if r.law_version_id not in wanted]
    changes += [(r.law_version_id, "repealed", end) for r, end in replaced if (r.on, r.end) != (False, end)]
    await conn.executemany("UPDATE law_reference SET status = $2, effective_to = $3 WHERE law_version_id = $1", changes)
    if back := [r for r in rows if r.law_version_id in wanted and not r.on]:
        dictionary = await IndexDictionary.load(conn)
        for row in back:
            await retag_one(conn, dictionary, "laws", {"id": row.law_version_id})
        await look_again(conn, dictionary.fingerprint)
    return len(changes)


async def stored_vectors(conn, doc_code: str, needed: Collection[str]) -> dict[str, str]:
    """이 법의 저장된 판(꺼진 줄 포함)에서 임베딩 입력 글이 같은 청크의 벡터."""
    rows = await conn.fetch("SELECT law_chunk_id, title, section_path, content FROM law_chunk JOIN law_reference USING (law_version_id)"
                            " WHERE law_chunk.doc_code = $1", doc_code)
    same = {r["law_chunk_id"]: text for r in rows if (text := embed_text(r["title"], None, None, r["section_path"], r["content"])) in needed}
    found = await conn.fetch("SELECT law_chunk_id, embedding::text AS vector FROM law_chunk WHERE law_chunk_id = ANY($1::text[])", list(same))
    return {same[r["law_chunk_id"]]: r["vector"] for r in found}


async def stored_category(conn, doc_code: str) -> str | None:
    return await conn.fetchval("SELECT category FROM law_reference WHERE doc_code = $1 ORDER BY effective_from DESC LIMIT 1", doc_code)


async def log_sync(conn, doc_code: str, added: Sequence[tuple], switched: int) -> None:
    """`added` 는 새 판마다 (판 이름, 원본의 SHA-256, 원본 주소, 바뀐 조문 수): 한 줄씩. 새 판 없이 켜짐이나 끝만 바뀌었으면(폐지 ·
    미뤄짐) 판 없이 한 줄."""
    rows = [(doc_code, *version) for version in added]
    if not rows and switched:
        rows = [(doc_code, None, None, None, 0)]
    await conn.executemany("INSERT INTO data_sync_log (sync_kind, source_key, sync_version, file_hash, raw_uri, changed_count, status)"
                           " VALUES ('law_sync', $1, $2, $3, $4, $5, 'synced')", rows)


# ---- 옛 번호(팩)의 줄

@dataclass(frozen=True)
class OldLaw:
    """옛 번호 `LAW-API-<일련번호>-P01 …` 로 여러 줄에 나뉜 법 하나."""
    serial: int
    is_rule: bool
    effective: date
    title: str
    category: str
    source_org: str | None
    doc_codes: tuple[str, ...]


async def old_laws(conn) -> list[OldLaw]:
    """새 번호로 옮기지 않은 옛 번호의 법. 바뀌지 않는 번호는 `sync.identify` 가 일련번호로 물어 앎.
    꺼진 줄은 제목이 같은 새 번호의 줄이 없을 때만: 회사가 뺐다가 다시 쓰는 법은 찾고, 이미 옮긴 법은 날마다 다시 묻지 않음."""
    rows = await conn.fetch(r"""
        WITH old AS (SELECT substring(doc_code from '\d+') AS serial, doc_code LIKE 'LAW-API-ADM-%' AS is_rule, min(effective_from) AS effective,
               regexp_replace(min(title), '^\[[^\]]*\] | \(\d+/\d+\)$', '', 'g') AS title, min(category) AS category,
               min(source_org) AS source_org, array_agg(doc_code ORDER BY doc_code) AS doc_codes, bool_or(status = 'active') AS used
        FROM law_reference WHERE doc_code ~ $2 GROUP BY 1, 2)
        SELECT * FROM old WHERE used OR NOT EXISTS (SELECT FROM law_reference n WHERE n.doc_code ~ $1
            AND regexp_replace(n.title, '\s', '', 'g') = regexp_replace(old.title, '\s', '', 'g'))
        ORDER BY is_rule, serial
    """, NUMBERED_SQL, f"^{DOC_CODE}({RULE})?[0-9]+{OLD_PART}")
    return [OldLaw(int(r["serial"]), r["is_rule"], r["effective"], r["title"], r["category"], r["source_org"], tuple(r["doc_codes"])) for r in rows]


async def old_by_title(conn) -> dict[str, list[OldLaw]]:
    """법제처에 묻지 않고 이은 옛 줄. 제목이 같은 새 번호가 하나일 때만. 행정규칙은 부처마다 같은 이름이 있을 수 있어 출처의 부처도 같아야 함."""
    numbers, found = {}, {}
    for r in await conn.fetch("SELECT DISTINCT doc_code, title, source_org FROM law_reference WHERE doc_code ~ $1", NUMBERED_SQL):
        law_id = r["doc_code"].removeprefix(DOC_CODE)
        numbers.setdefault(_same_law(law_id.startswith(RULE), r["title"], r["source_org"]), set()).add(law_id)
    for old in await old_laws(conn):
        same = numbers.get(_same_law(old.is_rule, old.title, old.source_org), ())
        if len(same) == 1:
            found.setdefault(*same, []).append(old)
    return found


def _same_law(is_rule: bool, title: str, source_org: str | None) -> tuple:
    return is_rule, "".join(title.split()), source_org if is_rule else None


async def turn_off_old(conn, doc_code: str, old: Sequence[OldLaw], today: date) -> int:
    """새 번호의 판이 시행을 시작한 법의 옛 줄을 끔(끝난 판도 셈: 폐지된 법의 옛 줄이 현행으로 남지 않게).
    법령 팩이 설치 중이면 끄지 않음: 팩은 이어서 넣을 때 이미 넣은 줄이 그대로인지 보므로, 상태가 바뀌면 늘 멈춤."""
    done = await conn.fetch(f"""
        UPDATE law_reference SET status = 'repealed' WHERE doc_code = ANY($2::text[]) AND status = 'active'
          AND EXISTS (SELECT FROM law_reference n WHERE n.doc_code = $1 AND n.status = 'active' AND n.effective_from <= $3)
          AND NOT {INSTALLING}
        RETURNING 1
    """, doc_code, [code for law in old for code in law.doc_codes], today)
    return len(done)


async def old_articles(conn, old: Sequence[OldLaw]) -> int:
    """새 번호로 처음 받을 때는 옛 줄을 합쳐 앞 판으로 셈."""
    if not old:
        return 0
    latest = max(old, key=lambda law: law.effective)
    rows = await conn.fetch("SELECT content_markdown FROM law_reference WHERE doc_code = ANY($1::text[])", list(latest.doc_codes))
    return sum(len(split_articles(r["content_markdown"])) for r in rows)
