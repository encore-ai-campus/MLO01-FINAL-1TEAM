"""법령 판의 저장: 임베딩 · 행 넣기(팩 설치와 동기화가 같이 씀), 받은 목록에 저장된 줄을 맞추는 규칙, 옛 번호의 줄 끄기.

판 하나가 `law_reference` 한 줄이고 이름은 `<시행일>-<일련번호>`. 번호가 그대로인데 시행 전에 글이 바뀐 판은 `.2`, `.3` 으로 새 줄을 넣음.
맞추는 규칙(`timeline` · `refetch_from` · `settle`)은 순수 함수이고 오늘 날짜를 보지 않음. 쓰는 판은 모두 `active` 이고 끝(`effective_to`)을
미리 적어 두므로 시행일이 되면 저절로 바뀜. `repealed` 는 쓰지 않는 줄을 끄는 데만 씀.
"""
import asyncio
import hashlib
import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from uuid import UUID

from rag_pipeline.embedding_slots import EMBED_BATCH, embedding_slot
from rag_pipeline.index_dictionary import IndexDictionary
from rag_pipeline.law.source import Entry
from rag_pipeline.pack_database import InstallError, column_list, insert_rows
from rag_shared.tokenize import tsv_source

LAW = ("law_version_id", "doc_code", "law_version", "title", "category", "source_org", "promulgated_date",
       "effective_from", "effective_to", "source_type", "raw_uri", "content_markdown", "status", "collected_at")
CHUNK = ("law_chunk_id", "law_version_id", "doc_code", "chunk_index", "section_path", "content")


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
        except Exception:
            raise InstallError("law embedding failed") from None
        if len(vectors) != len(batch) or any(_is_bad_vector(v) for v in vectors):
            raise InstallError("law embedding response does not match the 1024-dimensional contract")
        result.extend(vectors)
    return result


async def write_law(conn, law, chunks, vectors):
    """판 하나와 그 청크를 넣음. 부르는 쪽이 같은 트랜잭션에서 사전을 먼저 잠금(`lock_dictionary`)."""
    await IndexDictionary.load(conn)
    await insert_rows(conn, "law_reference", LAW, [law])
    await conn.executemany(f"""
        INSERT INTO law_chunk ({column_list(CHUNK)}, tsv, embedding)
        VALUES ($1, $2, $3, $4, $5, $6, to_tsvector('simple', $7), $8::halfvec)
    """, [(*(c[k] for k in CHUNK), tsv_source(law["title"], c["section_path"], c["content"]), str(v))
           for c, v in zip(chunks, vectors, strict=True)])


# ---- 받은 목록에 맞추는 규칙(순수 함수)

Key = tuple[date, int]  # (시행일, 일련번호)
_NAME = re.compile(r"(\d{8})-(\d+)(?:\.(\d+))?")


class LawRejected(Exception):
    """받은 답이 확인에 걸림: 그 법은 아무것도 바꾸지 않음. `code` 는 까닭의 이름."""

    def __init__(self, code: str, what: str) -> None:
        super().__init__(f"{what}: {code}")
        self.code = code


@dataclass(frozen=True)
class Stored:
    law_version_id: UUID
    entry: Entry
    revision: int
    on: bool
    end: date | None
    digest: str  # 글의 SHA-256
    searchable: bool  # 청크가 있음. 지워진 줄은 다시 켜지 않고 새로 넣음


@dataclass(frozen=True)
class Slot:
    """켜 둘 판 하나. `stored` 가 없으면 새로 넣음."""
    entry: Entry
    end: date | None
    stored: Stored | None
    revision: int


def version_name(entry: Entry, revision: int = 1) -> str:
    return f"{entry.effective:%Y%m%d}-{entry.serial}" + (f".{revision}" if revision > 1 else "")


def text_digest(markdown: str) -> str:
    return hashlib.sha256(markdown.encode()).hexdigest()


def timeline(entries: Sequence[Entry], since: date | None) -> list[Entry]:
    """온전한 목록인지 보고, 날짜마다 나중에 공포된 하나만 남겨 시행일 순으로. 폐지는 경계로 남김.
    `since` 가 없으면(처음) 현행 판부터, 현행 판이 없는 폐지된 법은 폐지 전 마지막 판부터."""
    ordered = sorted(entries, key=lambda e: (e.effective, e.promulgated, e.serial))
    current = [e.effective for e in ordered if e.state == "current"]
    if not ordered:
        raise LawRejected("EMPTY_LIST", "목록")
    if not current and not ordered[-1].repeals and any(e.state != "scheduled" for e in ordered):
        raise LawRejected("INCOMPLETE_LIST", "목록")
    if since is None and current:
        since = min(current)
    elif since is None and ordered[-1].repeals:
        since = max((e.effective for e in ordered if not e.repeals), default=None)
    by_day = {e.effective: e for e in ordered}
    return [e for day, e in by_day.items() if since is None or day >= since]


def refetch_from(line: Sequence[Entry], rows: Sequence[Stored]) -> date | None:
    """생긴 판과 사라진 판 가운데 가장 이른 시행일. 여기부터 뒤는 번호가 그대로여도 글이 달라졌을 수 있음. 바뀐 것이 없으면 None."""
    changed = {e.key for e in line if not e.repeals} ^ {r.entry.key for r in rows if r.on}
    return min(changed)[0] if changed else None


def _pick(entry: Entry, rows: Sequence[Stored], digest: str | None) -> tuple[Stored | None, int]:
    same = sorted((r for r in rows if r.entry.key == entry.key), key=lambda r: (r.on, r.revision), reverse=True)
    if digest is None:  # 다시 받지 않은 판: 켜져 있는 줄 그대로
        return same[0], same[0].revision
    for row in same:
        if row.digest == digest and row.searchable:
            return row, row.revision
    return None, 1 + max((r.revision for r in same), default=0)


def settle(line: Sequence[Entry], rows: Sequence[Stored], digests: dict[Key, str], last_end: date | None = None) -> list[Slot]:
    """남은 항목마다 켜 둘 줄 하나와 그 끝(다음 항목의 하루 전). 여기에 없는 줄은 모두 끔. `digests` 는 이번에 받은 글."""
    slots = []
    for entry, after in zip(line, [*line[1:], None]):
        if not entry.repeals:
            end = after.effective - timedelta(days=1) if after else last_end
            slots.append(Slot(entry, end, *_pick(entry, rows, digests.get(entry.key))))
    return slots


# ---- 저장된 줄

async def stored_versions(conn, doc_code: str) -> list[Stored]:
    rows = await conn.fetch("""
        SELECT law_version_id, law_version, promulgated_date, status, effective_to,
               encode(sha256(convert_to(content_markdown, 'UTF8')), 'hex') AS digest,
               EXISTS (SELECT FROM law_chunk c WHERE c.law_version_id = r.law_version_id) AS searchable
        FROM law_reference r WHERE doc_code = $1 ORDER BY effective_from, law_version
    """, doc_code)
    found = []
    for r in rows:
        day, serial, revision = _NAME.fullmatch(r["law_version"]).groups()
        effective = date.fromisoformat(day)
        found.append(Stored(r["law_version_id"], Entry(effective, r["promulgated_date"] or effective, int(serial)), int(revision or 1),
                            r["status"] == "active", r["effective_to"], r["digest"], r["searchable"]))
    return found


async def switch_versions(conn, slots: Sequence[Slot], rows: Sequence[Stored]) -> int:
    """있는 줄의 켜짐과 끝을 맞춤. 다른 줄만 쓰고 그 수를 돌려줌."""
    wanted = {s.stored.law_version_id: s.end for s in slots if s.stored}
    changes = [(r.law_version_id, "active", wanted[r.law_version_id]) for r in rows
               if r.law_version_id in wanted and (r.on, r.end) != (True, wanted[r.law_version_id])]
    changes += [(r.law_version_id, "repealed", r.end) for r in rows if r.on and r.law_version_id not in wanted]
    await conn.executemany("UPDATE law_reference SET status = $2, effective_to = $3 WHERE law_version_id = $1", changes)
    return len(changes)


# ---- 옛 번호(팩)의 줄

@dataclass(frozen=True)
class OldLaw:
    """옛 번호 `LAW-API-<일련번호>-P01 …` 로 여러 줄에 나뉜 법 하나."""
    serial: int
    is_rule: bool
    effective: date
    title: str
    category: str
    doc_codes: tuple[str, ...]


async def old_laws(conn) -> list[OldLaw]:
    """켜져 있는 옛 번호의 법. 바뀌지 않는 번호는 `sync.identify` 가 일련번호로 물어 앎."""
    rows = await conn.fetch(r"""
        SELECT substring(doc_code from '\d+') AS serial, doc_code LIKE 'LAW-API-ADM-%' AS is_rule, min(effective_from) AS effective,
               regexp_replace(min(title), '^\[[^\]]*\] | \(\d+/\d+\)$', '', 'g') AS title, min(category) AS category,
               array_agg(doc_code ORDER BY doc_code) AS doc_codes
        FROM law_reference WHERE status = 'active' AND doc_code ~ '^LAW-API-(ADM-)?\d+-P\d+$'
        GROUP BY 1, 2 ORDER BY 2, 1
    """)
    return [OldLaw(int(r["serial"]), r["is_rule"], r["effective"], r["title"], r["category"], tuple(r["doc_codes"])) for r in rows]


async def turn_off_old(conn, doc_code: str, old: Sequence[OldLaw], today: date) -> int:
    """새 번호의 판이 시행을 시작한 법의 옛 줄을 끔(끝난 판도 셈: 폐지된 법의 옛 줄이 현행으로 남지 않게).
    법령 팩이 설치 중이면 끄지 않음: 팩은 이어서 넣을 때 이미 넣은 줄이 그대로인지 보므로, 상태가 바뀌면 늘 멈춤."""
    done = await conn.fetch("""
        UPDATE law_reference SET status = 'repealed' WHERE doc_code = ANY($2::text[]) AND status = 'active'
          AND EXISTS (SELECT FROM law_reference n WHERE n.doc_code = $1 AND n.status = 'active' AND n.effective_from <= $3)
          AND NOT EXISTS (SELECT FROM pipeline_checkpoint WHERE pipeline_name LIKE 'external-pack:%'
                          AND metadata_json->>'kind' = 'law' AND metadata_json->>'status' = 'installing')
        RETURNING 1
    """, doc_code, [code for law in old for code in law.doc_codes], today)
    return len(done)
