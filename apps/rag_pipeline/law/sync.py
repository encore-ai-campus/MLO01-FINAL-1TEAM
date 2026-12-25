"""법 하나를 맞춤: 목록 → 정하기 → 본문 → 확인 → 원본 보관 → 청크 · 임베딩 → 한 트랜잭션에 넣기.

법 하나가 한 단위. 하나라도 받지 못하거나 확인에 걸리면 예외(`LawSourceError` · `LawRejected` · 청크 상한 · 임베딩 · 저장소 · DB)로
끝나고 그 법은 아무것도 바뀌지 않음. 어떤 법을 부를지, 실패를 어떻게 셀지는 부르는 쪽(작업)의 일. 같은 법을 둘이 함께 돌리지 않는
것도 부르는 쪽의 잠금이 지킴. 임베딩 몫을 연결의 잠금으로 나누므로 트랜잭션 밖에서 부름.
"""
import asyncio
import hashlib
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from uuid import uuid4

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
    """동기화 한 번이 쓰는 바깥 연결과 임베딩 값."""
    source: LawSource
    raw_store: LawRawStore
    embedder: object
    tokenizer: Tokenizer
    slots: int = 1
    max_tokens: int = EMBED_MAX_TOKENS


@dataclass(frozen=True)
class Outcome:
    added: tuple[str, ...] = ()  # 새로 넣은 판 이름
    changed_articles: int = 0  # 새 판마다 앞 판과 다른 조문 수의 합
    switched: int = 0  # 켜짐이나 끝이 바뀐 줄
    old_off: int = 0  # 끈 옛 번호의 줄
    ended: bool = False  # 없어진 행정규칙의 끝을 이번에 적음: 사람이 새 번호를 찾아 더해야 함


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


async def sync_law(conn, law_id: str, tools: LawTools, *, old: Sequence[OldLaw] = (), accept: Collection[str] = (),
                   today: date | None = None) -> Outcome:
    """`law_id` 는 `001872` · `ADM-21828`. `old` 는 이 법의 옛 줄, `accept` 는 조문이 절반 아래로 줄었어도 받을 판 이름(`20261008-285279`)."""
    today = today or today_kst()
    doc_code = f"LAW-API-{law_id}"
    rows = await stored_versions(conn, doc_code)
    if law_id.startswith(RULE):
        got = await _receive_rule(tools.source, law_id.removeprefix(RULE), rows, old, today)
    else:
        got = await _receive_law(tools.source, law_id, rows)
    slots = settle(got.line, rows, {key: text_digest(body.text.markdown) for key, body in got.bodies.items()}, got.last_end)
    changes = await _check(conn, got, slots, old, accept)
    fresh = await _prepare(conn, doc_code, got.bodies, slots, tools)
    category = await _category(conn, doc_code, old)
    async with conn.transaction():
        await lock_dictionary(conn)
        for version in fresh:
            await write_law(conn, version.law | {"category": category}, version.chunks, version.vectors)
        switched = await switch_versions(conn, slots, rows)
        old_off = await turn_off_old(conn, doc_code, old, today)
        await _log(conn, doc_code, fresh, changes, switched)
    return Outcome(tuple(v.law["law_version"] for v in fresh), sum(changes.values()), switched, old_off, got.ended)


# ---- 받기

async def _receive_law(source: LawSource, number: str, rows: Sequence[Stored]) -> _Received:
    since = min((r.entry.effective for r in rows), default=None)
    entries = await source.versions(number, since)
    if since and not any(e.state == "current" for e in entries):  # 폐지됐거나, 저장된 판보다 이른 개정이 끼어들었을 수 있음
        entries = await source.versions(number, None)
        since = min([since, *(e.effective for e in entries if e.state != "past")])
    line = timeline(entries, since)
    first = refetch_from(line, rows)
    bodies = {}
    for entry in line:
        if first is None or entry.repeals or entry.effective < first:
            continue
        body = await source.law(entry.serial, entry.effective)
        if (body.text.number, body.text.effective) != (number, entry.effective):
            raise LawRejected("OTHER_LAW", version_name(entry))
        bodies[entry.key] = body
    return _Received(line, bodies)


async def _receive_rule(source: LawSource, number: str, rows: Sequence[Stored], old: Sequence[OldLaw], today: date) -> _Received:
    """행정규칙은 목록이 없어 저장된 판 뒤에 지금 판을 이음. 시행 예정과 멈춘 사이의 판은 받을 길이 없음."""
    on = [r for r in rows if r.on]
    body = await source.rule(number)
    if gone := body is None:
        serial = max((r.entry for r in on), key=lambda e: e.effective).serial if on else max((o.serial for o in old), default=None)
        body = await source.rule_version(serial) if serial else None
        if body is None or body.text.in_force:  # "없음"이 진짜인지 알 수 없음: 장애로 봄
            raise LawSourceError("NO_SUCH_RULE", number)
    if body.text.number != number:
        raise LawRejected("OTHER_LAW", number)
    entry = Entry(body.text.effective, body.text.promulgated, body.text.serial)
    line = [r.entry for r in on if r.entry.effective < entry.effective] + [entry]
    held = next((r for r in on if r.entry.key == entry.key), None)
    bodies = {} if held else {entry.key: body}
    if not gone:
        return _Received(line, bodies)
    ended_on = held.end if held else None  # 이미 적은 끝은 그대로: 날마다 다시 적으면 하루씩 밀림
    return _Received(line, bodies, ended_on or today - timedelta(days=1), ended_on is None)


# ---- 확인

async def _check(conn, got: _Received, slots: Sequence[Slot], old: Sequence[OldLaw], accept: Collection[str]) -> dict[Key, int]:
    """조문이 하나 이상이고 앞 판의 절반 아래로 줄지 않았는지. 새로 넣을 판마다 앞 판과 다른 조문의 수를 돌려줌."""
    changes = {}
    for slot in slots:
        body = got.bodies.get(slot.entry.key)
        if body is None:
            continue
        name = version_name(slot.entry)
        if not body.text.articles:
            raise LawRejected("NO_ARTICLE", name)
        at = got.line.index(slot.entry)
        before = await _markdown(conn, got, slots, got.line[at - 1]) if at else None
        count = len(split_articles(before)) if before is not None else await _old_articles(conn, old) if not at else 0
        if body.text.articles * 2 < count and name not in accept:
            raise LawRejected("SHRUNK", name)
        if slot.stored is None:
            now, then = split_articles(body.text.markdown), split_articles(before or "")
            changes[slot.entry.key] = len({heading for heading, _ in set(now) ^ set(then)})
    return changes


async def _markdown(conn, got: _Received, slots: Sequence[Slot], entry: Entry) -> str | None:
    """앞 판의 글. 앞이 폐지면 견줄 것이 없음."""
    if entry.key in got.bodies:
        return got.bodies[entry.key].text.markdown
    stored = next((s.stored for s in slots if s.entry.key == entry.key), None)
    if stored is None:
        return None
    return await conn.fetchval("SELECT content_markdown FROM law_reference WHERE law_version_id = $1", stored.law_version_id)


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
    key: Key
    digest: str  # 원본의 SHA-256
    law: dict
    chunks: list[dict]
    vectors: list


async def _prepare(conn, doc_code: str, bodies: dict[Key, LawBody], slots: Sequence[Slot], tools: LawTools) -> list[_Version]:
    """새로 넣을 판의 원본을 보관하고 청크와 벡터를 만듦. 입력 글이 이 법의 다른 판과 같은 청크는 벡터를 다시 씀(경계 계약 3.5)."""
    fresh = [slot for slot in slots if slot.stored is None]
    if not fresh:
        return []
    drafts = []
    for slot in fresh:
        body = bodies[slot.entry.key]
        name, uri = await _keep_raw(tools.raw_store, doc_code, slot, body)
        text = body.text
        law = {"law_version_id": uuid4(), "doc_code": doc_code, "law_version": name, "title": text.title,
               "source_org": f"{ORGANIZATIONS[doc_code.startswith(f'LAW-API-{RULE}')]} ({text.ministry or '법제처'})"[:128],
               "promulgated_date": text.promulgated, "effective_from": text.effective, "effective_to": slot.end,
               "source_type": "api", "raw_uri": uri, "content_markdown": text.markdown, "status": "active",
               "collected_at": datetime.now(KST)}
        drafts.append(_Version(slot.entry.key, hashlib.sha256(body.raw).hexdigest(), law, _chunks(law, tools), []))
    needed = {c["embed_text"]: c for draft in drafts for c in draft.chunks}
    vectors = await _stored_vectors(conn, doc_code, needed)
    missing = [c for text, c in needed.items() if text not in vectors]
    vectors |= zip((c["embed_text"] for c in missing), await embed_law(conn, missing, tools.embedder, tools.slots), strict=True)
    return [replace(draft, vectors=[vectors[c["embed_text"]] for c in draft.chunks]) for draft in drafts]


async def _keep_raw(store: LawRawStore, doc_code: str, slot: Slot, body: LawBody) -> tuple[str, str]:
    """(판 이름, 주소). 넣다가 실패한 날 같은 이름으로 다른 글을 이미 썼으면 다음 번호를 씀: 한 번 쓴 원본은 바꾸지 않음."""
    revision = slot.revision
    while True:
        name = version_name(slot.entry, revision)
        if uri := await asyncio.to_thread(store.put_once, law_raw_key(doc_code, name, body.suffix), body.raw):
            return name, uri
        revision += 1


def _chunks(law: dict, tools: LawTools) -> list[dict]:
    meta = {"doc_id": law["doc_code"], "title": law["title"], "doc_version": law["law_version"]}
    return [{"law_chunk_id": c.chunk_id, "law_version_id": law["law_version_id"], "doc_code": law["doc_code"], "chunk_index": i,
             "section_path": c.section_path, "content": c.content, "embed_text": c.embed_text}
            for i, c in enumerate(chunk_markdown(meta, law["content_markdown"], tools.tokenizer, tools.max_tokens), 1)]


async def _stored_vectors(conn, doc_code: str, needed: Collection[str]) -> dict[str, str]:
    rows = await conn.fetch("SELECT law_chunk_id, title, section_path, content FROM law_chunk JOIN law_reference USING (law_version_id)"
                            " WHERE law_chunk.doc_code = $1", doc_code)
    same = {r["law_chunk_id"]: text for r in rows if (text := embed_text(r["title"], None, None, r["section_path"], r["content"])) in needed}
    found = await conn.fetch("SELECT law_chunk_id, embedding::text AS vector FROM law_chunk WHERE law_chunk_id = ANY($1::text[])", list(same))
    return {same[r["law_chunk_id"]]: r["vector"] for r in found}


# ---- 넣기

async def _category(conn, doc_code: str, old: Sequence[OldLaw]) -> str:
    kept = await conn.fetchval("SELECT category FROM law_reference WHERE doc_code = $1 ORDER BY effective_from DESC LIMIT 1", doc_code)
    return kept or next((law.category for law in old), ADDED)


async def _log(conn, doc_code: str, fresh: Sequence[_Version], changes: dict[Key, int], switched: int) -> None:
    """새 판마다 한 줄. 새 판 없이 켜짐이나 끝만 바뀌었으면(폐지 · 미뤄짐) 판 없이 한 줄."""
    rows = [(doc_code, v.law["law_version"], v.digest, v.law["raw_uri"], changes[v.key]) for v in fresh]
    if not rows and switched:
        rows = [(doc_code, None, None, None, 0)]
    await conn.executemany("INSERT INTO data_sync_log (sync_kind, source_key, sync_version, file_hash, raw_uri, changed_count, status)"
                           " VALUES ('law_sync', $1, $2, $3, $4, $5, 'synced')", rows)
