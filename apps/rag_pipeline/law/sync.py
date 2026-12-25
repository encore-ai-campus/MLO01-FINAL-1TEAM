"""법 하나를 맞춤: 목록 → 정하기 → 본문 → 확인 → 원본 보관 → 청크 · 임베딩 → 한 트랜잭션에 넣기.

법 하나가 한 단위. 하나라도 받지 못하거나 확인에 걸리면 예외(`LawSourceError` · `LawRejected` · 청크 상한 · 임베딩 · 저장소 · DB)로
끝나고 그 법은 아무것도 바뀌지 않음. 어떤 법을 부를지, 실패를 어떻게 셀지는 부르는 쪽(작업)의 일. 같은 법을 둘이 함께 돌리지 않는
것도 부르는 쪽의 잠금이 지킴. 임베딩 몫을 연결의 잠금으로 나누므로 트랜잭션 밖에서 부름.
"""
import asyncio
import hashlib
from bisect import bisect_left
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from uuid import uuid4

import asyncpg
from tokenizers import Tokenizer

from rag_pipeline.index_dictionary import lock_dictionary
from rag_pipeline.law.convert import split_articles
from rag_pipeline.law.source import Entry, LawBody, LawSource, LawSourceError
from rag_pipeline.law.store import (
    Key,
    LawRejected,
    OldLaw,
    Slot,
    Stored,
    embed_law,
    refetch_from,
    settle,
    stored_versions,
    switch_versions,
    text_digest,
    timeline,
    turn_off_old,
    version_name,
    write_law,
)
from rag_pipeline.storage import LawRawStore, law_raw_key
from rag_shared.chunking import chunk_markdown
from rag_shared.current_version import KST, today_kst
from rag_shared.embed_tokens import EMBED_MAX_TOKENS
from rag_shared.embedding import embed_text

RULE = "ADM-"  # 행정규칙의 번호 앞에 붙음: `ADM-21828`. 법령은 `001872`
ADDED = "company_added"  # 옛 줄이 없는 법(회사가 더함)의 분류
ORGANIZATIONS = {True: "법제처 행정규칙", False: "법제처 국가법령정보센터"}


@dataclass(frozen=True)
class LawTools:
    """동기화 한 번이 쓰는 연결과 값. `conn` 은 `rag_pipeline` 으로 붙은 한 연결(트랜잭션 밖)."""
    conn: asyncpg.Connection
    source: LawSource
    raw_store: LawRawStore
    embedder: object
    tokenizer: Tokenizer
    slots: int = 1
    max_tokens: int = EMBED_MAX_TOKENS
    today: date = field(default_factory=today_kst)


@dataclass(frozen=True)
class Outcome:
    added: tuple[str, ...] = ()  # 새로 넣은 판 이름
    changed_articles: int = 0  # 새 판마다 앞 판과 다른 조문 수의 합
    switched: int = 0  # 켜짐이나 끝이 바뀐 줄
    old_off: int = 0  # 끈 옛 번호의 줄
    ended: bool = False  # 없어진 행정규칙의 끝을 이번에 적음: 사람이 새 번호를 찾아 더해야 함


@dataclass(frozen=True)
class _Law:
    """맞추는 법 하나: 저장된 줄과 옛 번호의 줄."""
    number: str
    is_rule: bool
    doc_code: str
    rows: list[Stored]
    old: Sequence[OldLaw]


@dataclass(frozen=True)
class _Received:
    """받은 것과 정한 것. `line` 은 시행일 순의 판(폐지 포함), `bodies` 는 이번에 받은 본문."""
    line: list[Entry]
    bodies: dict[Key, LawBody] = field(default_factory=dict)
    last_end: date | None = None
    ended: bool = False


async def identify(source: LawSource, old: OldLaw) -> str:
    """옛 줄의 일련번호로 본문을 한 번 불러 바뀌지 않는 번호를 앎. 이름이 다르면 다른 법으로 보고 거절."""
    body = await (source.rule_version(old.serial) if old.is_rule else source.law(old.serial, old.effective))
    if body is None:
        raise LawSourceError("NO_SUCH_RULE", str(old.serial))
    if "".join(body.text.title.split()) != "".join(old.title.split()):
        raise LawRejected("OTHER_TITLE", str(old.serial))
    return f"{RULE}{body.text.number}" if old.is_rule else body.text.number


async def sync_law(law_id: str, tools: LawTools, *, old: Sequence[OldLaw] = (), accept: Collection[str] = ()) -> Outcome:
    """`law_id` 는 `001872` · `ADM-21828`. `old` 는 이 법의 옛 줄, `accept` 는 조문이 절반 아래로 줄었어도 받을 판 이름(`20261008-285279`)."""
    conn, doc_code = tools.conn, f"LAW-API-{law_id}"
    rows = await stored_versions(conn, doc_code)
    law = _Law(law_id.removeprefix(RULE), law_id.startswith(RULE), doc_code, rows, old)
    got = await (_receive_rule(law, tools) if law.is_rule else _receive_law(law, tools.source))
    slots = settle(got.line, rows, {key: text_digest(body.text.markdown) for key, body in got.bodies.items()}, got.last_end)
    await _check(conn, law, got, accept)
    fresh = await _prepare(law, got, slots, tools)
    async with conn.transaction():
        await lock_dictionary(conn)
        for version in fresh:
            await write_law(conn, version.row, version.chunks, version.vectors)
        switched = await switch_versions(conn, slots, rows)
        old_off = await turn_off_old(conn, doc_code, old, tools.today)
        await _log(conn, doc_code, fresh, switched)
    return Outcome(tuple(v.row["law_version"] for v in fresh), sum(v.changed for v in fresh), switched, old_off, got.ended)


# ---- 받기

async def _entries(source: LawSource, number: str, since: date | None) -> tuple[list[Entry], date | None]:
    """(목록, 어느 시행일부터 볼지). 저장된 판이 있으면 그 첫 시행일부터 물음."""
    entries = await source.versions(number, since)
    if since is None or any(e.state == "current" for e in entries):
        return entries, since
    entries = await source.versions(number, None)  # 폐지됐거나, 저장된 판보다 이른 개정이 끼어들었을 수 있음
    return entries, min([since, *(e.effective for e in entries if e.state != "past")])


async def _receive_law(law: _Law, source: LawSource) -> _Received:
    line = timeline(*await _entries(source, law.number, min((r.entry.effective for r in law.rows), default=None)))
    first = refetch_from(line, law.rows)
    live = [e for e in line if not e.repeals]
    bodies = {}
    for entry in live[bisect_left(live, first, key=lambda e: e.effective):] if first else ():
        body = await source.law(entry.serial, entry.effective)
        if (body.text.number, body.text.effective) != (law.number, entry.effective):
            raise LawRejected("OTHER_LAW", version_name(entry))
        bodies[entry.key] = body
    return _Received(line, bodies)


async def _repealed_rule(law: _Law, source: LawSource) -> LawBody:
    """"없음"이라는 답이 온 규칙을 마지막 일련번호로 한 번 더 물음. 없어졌다고 확인되지 않으면 장애로 봄."""
    on = [r.entry for r in law.rows if r.on]
    last = max(on, key=lambda e: e.effective, default=None) or max(law.old, key=lambda o: o.effective, default=None)
    body = await source.rule_version(last.serial) if last else None
    if body is None or body.text.in_force:
        raise LawSourceError("NO_SUCH_RULE", law.number)
    return body


async def _receive_rule(law: _Law, tools: LawTools) -> _Received:
    """행정규칙은 목록이 없어 저장된 판 뒤에 지금 판을 이음. 시행 예정과 멈춘 사이의 판은 받을 길이 없음."""
    now = await tools.source.rule(law.number)
    body = now or await _repealed_rule(law, tools.source)
    if body.text.number != law.number:
        raise LawRejected("OTHER_LAW", law.number)
    entry = Entry(body.text.effective, body.text.promulgated, body.text.serial)
    on = [r for r in law.rows if r.on]
    line = [r.entry for r in on if r.entry.effective < entry.effective] + [entry]
    held = next((r for r in on if r.entry.key == entry.key), None)
    bodies = {} if held else {entry.key: body}
    if now:
        return _Received(line, bodies)
    if held and held.end:  # 이미 적은 끝은 그대로: 날마다 다시 적으면 하루씩 밀림
        return _Received(line, bodies, held.end)
    return _Received(line, bodies, tools.today - timedelta(days=1), True)


# ---- 확인

async def _check(conn, law: _Law, got: _Received, accept: Collection[str]) -> None:
    """조문이 하나 이상이고 앞 판의 절반 아래로 줄지 않았는지."""
    for entry in got.line:
        if entry.key not in got.bodies:
            continue
        count, name = got.bodies[entry.key].text.articles, version_name(entry)
        if not count:
            raise LawRejected("NO_ARTICLE", name)
        before = await _before(conn, law, got, entry)
        least = await _old_articles(conn, law.old) if before is None and entry is got.line[0] else len(split_articles(before or ""))
        if count * 2 < least and name not in accept:
            raise LawRejected("SHRUNK", f"{law.doc_code}@{name}")


async def _before(conn, law: _Law, got: _Received, entry: Entry) -> str | None:
    """시행일 순으로 앞 판의 글. 처음이거나 앞이 폐지면 견줄 것이 없음."""
    at = got.line.index(entry)
    if not at:
        return None
    last = got.line[at - 1]
    if last.key in got.bodies:
        return got.bodies[last.key].text.markdown
    stored = next((r for r in law.rows if r.on and r.entry.key == last.key), None)
    return stored and await conn.fetchval("SELECT content_markdown FROM law_reference WHERE law_version_id = $1", stored.law_version_id)


async def _old_articles(conn, old: Sequence[OldLaw]) -> int:
    """새 번호로 처음 받을 때는 옛 줄을 합쳐 앞 판으로 셈."""
    if not old:
        return 0
    latest = max(old, key=lambda law: law.effective)
    rows = await conn.fetch("SELECT content_markdown FROM law_reference WHERE doc_code = ANY($1::text[])", list(latest.doc_codes))
    return sum(len(split_articles(r["content_markdown"])) for r in rows)


# ---- 원본 · 청크 · 임베딩

@dataclass(frozen=True)
class _Version:
    row: dict
    raw_digest: str
    changed: int  # 앞 판과 다른 조문 수
    chunks: list[dict]
    vectors: Sequence = ()


async def _prepare(law: _Law, got: _Received, slots: Sequence[Slot], tools: LawTools) -> list[_Version]:
    """새로 넣을 판의 원본을 보관하고 청크와 벡터를 만듦. 입력 글이 이 법의 다른 판과 같은 청크는 벡터를 다시 씀(경계 계약 3.5)."""
    drafts = [await _draft(law, got, slot, tools) for slot in slots if slot.stored is None]
    if not drafts:
        return []
    needed = {c["embed_text"]: c for draft in drafts for c in draft.chunks}
    vectors = await _stored_vectors(tools.conn, law.doc_code, needed)
    missing = [c for text, c in needed.items() if text not in vectors]
    made = await embed_law(tools.conn, missing, tools.embedder, tools.slots)
    vectors |= zip((c["embed_text"] for c in missing), made, strict=True)
    return [replace(draft, vectors=[vectors[c["embed_text"]] for c in draft.chunks]) for draft in drafts]


async def _draft(law: _Law, got: _Received, slot: Slot, tools: LawTools) -> _Version:
    body = got.bodies[slot.entry.key]
    text = body.text
    name, uri = await _keep_raw(tools.raw_store, law.doc_code, slot, body)
    row = {"law_version_id": uuid4(), "doc_code": law.doc_code, "law_version": name, "title": text.title,
           "category": await _category(tools.conn, law), "source_org": f"{ORGANIZATIONS[law.is_rule]} ({text.ministry})"[:128],
           "promulgated_date": text.promulgated, "effective_from": text.effective, "effective_to": slot.end,
           "source_type": "api", "raw_uri": uri, "content_markdown": text.markdown, "status": "active",
           "collected_at": datetime.now(KST)}
    before = await _before(tools.conn, law, got, slot.entry)
    differs = set(split_articles(text.markdown)) ^ set(split_articles(before or ""))
    return _Version(row, hashlib.sha256(body.raw).hexdigest(), len({heading for heading, _ in differs}), _chunks(row, tools))


async def _keep_raw(store: LawRawStore, doc_code: str, slot: Slot, body: LawBody) -> tuple[str, str]:
    """(판 이름, 주소). 넣다가 실패한 날 같은 이름으로 다른 글을 이미 썼으면 다음 번호를 씀: 한 번 쓴 원본은 바꾸지 않음."""
    revision = slot.revision
    while True:
        name = version_name(slot.entry, revision)
        if uri := await asyncio.to_thread(store.put_once, law_raw_key(doc_code, name, body.suffix), body.raw):
            return name, uri
        revision += 1


def _chunks(row: dict, tools: LawTools) -> list[dict]:
    meta = {"doc_id": row["doc_code"], "title": row["title"], "doc_version": row["law_version"]}
    return [{"law_chunk_id": c.chunk_id, "law_version_id": row["law_version_id"], "doc_code": row["doc_code"], "chunk_index": i,
             "section_path": c.section_path, "content": c.content, "embed_text": c.embed_text}
            for i, c in enumerate(chunk_markdown(meta, row["content_markdown"], tools.tokenizer, tools.max_tokens), 1)]


async def _stored_vectors(conn, doc_code: str, needed: Collection[str]) -> dict[str, str]:
    rows = await conn.fetch("SELECT law_chunk_id, title, section_path, content FROM law_chunk JOIN law_reference USING (law_version_id)"
                            " WHERE law_chunk.doc_code = $1", doc_code)
    same = {r["law_chunk_id"]: text for r in rows if (text := embed_text(r["title"], None, None, r["section_path"], r["content"])) in needed}
    found = await conn.fetch("SELECT law_chunk_id, embedding::text AS vector FROM law_chunk WHERE law_chunk_id = ANY($1::text[])", list(same))
    return {same[r["law_chunk_id"]]: r["vector"] for r in found}


async def _category(conn, law: _Law) -> str:
    kept = await conn.fetchval("SELECT category FROM law_reference WHERE doc_code = $1 ORDER BY effective_from DESC LIMIT 1", law.doc_code)
    return kept or next((old.category for old in law.old), ADDED)


# ---- 넣기

async def _log(conn, doc_code: str, fresh: Sequence[_Version], switched: int) -> None:
    """새 판마다 한 줄. 새 판 없이 켜짐이나 끝만 바뀌었으면(폐지 · 미뤄짐) 판 없이 한 줄."""
    rows = [(doc_code, v.row["law_version"], v.raw_digest, v.row["raw_uri"], v.changed) for v in fresh]
    if not rows and switched:
        rows = [(doc_code, None, None, None, 0)]
    await conn.executemany("INSERT INTO data_sync_log (sync_kind, source_key, sync_version, file_hash, raw_uri, changed_count, status)"
                           " VALUES ('law_sync', $1, $2, $3, $4, $5, 'synced')", rows)
