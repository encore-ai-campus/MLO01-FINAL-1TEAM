"""법 하나를 맞춤: 목록 → 정하기 → 본문 → 확인 → 원본 보관 → 청크 · 임베딩 → 한 트랜잭션에 넣기.

법 하나가 한 단위. 하나라도 받지 못하거나 확인에 걸리면 예외(`LawSourceError` · `LawRejected` · 청크 상한 · 임베딩 · 저장소 · DB)로
끝나고 그 법은 아무것도 바뀌지 않음. 어떤 법을 부를지, 실패를 어떻게 셀지는 부르는 쪽(작업)의 일. 같은 법을 둘이 함께 돌리지 않는
것도 부르는 쪽의 잠금이 지킴. 임베딩 몫을 연결의 잠금으로 나누므로 트랜잭션 밖에서 부름.
"""
import asyncio
import hashlib
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from uuid import uuid4

import asyncpg
from tokenizers import Tokenizer

from rag_pipeline.index_dictionary import lock_dictionary
from rag_pipeline.index_profile import in_use
from rag_pipeline.law.ports import LawBody, LawSource, LawSourceError
from rag_pipeline.law.receive import Law, Received, check, receive
from rag_pipeline.law.store import (
    OldLaw,
    embed_law,
    log_sync,
    stored_category,
    stored_vectors,
    stored_versions,
    switch_versions,
    turn_off,
    turn_off_old,
    write_law,
)
from rag_pipeline.law.versions import Key, LawRejected, Slot, last_used, settle, text_digest, version_name
from rag_pipeline.law_links import save_alias
from rag_pipeline.storage import LawRawStore, law_raw_key
from rag_shared.chunking import Cut, chunk_markdown
from rag_shared.current_version import KST, today_kst
from rag_shared.embed_tokens import EMBED_MAX_TOKENS
from rag_shared.laws import DOC_CODE, RULE, split_articles

ADDED = "company_added"  # 옛 줄이 없는 법(회사가 더함)의 분류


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
    conn, doc_code = tools.conn, f"{DOC_CODE}{law_id}"
    rows = await stored_versions(conn, doc_code)
    law = Law(law_id.removeprefix(RULE), law_id.startswith(RULE), doc_code, rows, old)
    got = await receive(law, tools.source, tools.today)
    slots = settle(got.line, rows, {key: text_digest(body.text.markdown) for key, body in got.bodies.items()}, got.last_end)
    previous = await check(conn, got, slots, accept)
    fresh = await _prepare(got, slots, previous, tools)
    async with conn.transaction():
        await lock_dictionary(conn)
        for version in fresh:
            await write_law(conn, version.row, version.chunks, version.vectors)
        switched = await switch_versions(conn, slots, rows)
        old_off = await turn_off_old(conn, doc_code, old, tools.today)
        await log_sync(conn, doc_code, [(v.row["law_version"], v.raw_digest, v.row["raw_uri"], v.changed) for v in fresh], switched + old_off)
        if got.line and not law.is_rule:
            await save_alias(conn, law_id, max(got.line, key=lambda e: e.key).alias)
    return Outcome(tuple(v.row["law_version"] for v in fresh), sum(v.changed for v in fresh), switched, old_off, got.ended)


async def drop_law(conn, law_id: str, old: Sequence[OldLaw] = ()) -> int:
    """회사가 뺀 법의 켜진 줄을 모두 끔. 끈 줄 수. 청크는 남으므로 다시 쓰면 임베딩 없이 켜짐."""
    doc_code = f"{DOC_CODE}{law_id}"
    async with conn.transaction():
        off = await turn_off(conn, [doc_code, *(code for law in old for code in law.doc_codes)])
        await log_sync(conn, doc_code, [], off)
    return off


async def use_stored(conn, law_id: str, old: Sequence[OldLaw], today: date) -> int:
    """법제처에 묻지 않고 저장된 것만으로: 모두 꺼진 법은 끄기 전에 쓰던 판을 그 기간 그대로 다시 켜고, 옛 줄은 새 줄이 있으므로 끔. 고친 줄 수."""
    doc_code = f"{DOC_CODE}{law_id}"
    rows = await stored_versions(conn, doc_code)
    slots = [] if any(r.on for r in rows) else [Slot(r.entry, r.end, r, r.revision) for r in last_used(rows)]
    async with conn.transaction():
        await lock_dictionary(conn)
        changed = (await switch_versions(conn, slots, rows) if slots else 0) + await turn_off_old(conn, doc_code, old, today)
        await log_sync(conn, doc_code, [], changed)
    return changed


# ---- 원본 · 청크 · 임베딩

@dataclass(frozen=True)
class _Version:
    row: dict
    raw_digest: str
    changed: int  # 앞 판과 다른 조문 수
    chunks: list[dict]
    vectors: Sequence = ()


async def _prepare(got: Received, slots: Sequence[Slot], previous: dict[Key, str], tools: LawTools) -> list[_Version]:
    """새로 넣을 판의 원본을 보관하고 청크와 벡터를 만듦. 입력 글이 이 법의 다른 판과 같은 청크는 벡터를 다시 씀(경계 계약 3.5)."""
    fresh = [slot for slot in slots if slot.stored is None]
    if not fresh:
        return []
    category = await stored_category(tools.conn, got.law.doc_code) or next((old.category for old in got.law.old), ADDED)
    drafts = [await _draft(got, slot, previous[slot.entry.key], tools) for slot in fresh]
    needed = {c["embed_text"]: c for draft in drafts for c in draft.chunks}
    vectors = await stored_vectors(tools.conn, got.law.doc_code, needed)
    missing = [c for text, c in needed.items() if text not in vectors]
    made = await embed_law(tools.conn, missing, tools.embedder, tools.slots)
    vectors |= zip((c["embed_text"] for c in missing), made, strict=True)
    return [replace(d, row=d.row | {"category": category}, vectors=[vectors[c["embed_text"]] for c in d.chunks]) for d in drafts]


async def _draft(got: Received, slot: Slot, before: str, tools: LawTools) -> _Version:
    body, doc_code = got.bodies[slot.entry.key], got.law.doc_code
    text = body.text
    name, uri = await _keep_raw(tools.raw_store, doc_code, slot, body)
    row = {"law_version_id": uuid4(), "doc_code": doc_code, "law_version": name, "title": text.title, "source_org": text.source_org[:128],
           "promulgated_date": text.promulgated, "effective_from": text.effective, "effective_to": slot.end,
           "source_type": "api", "raw_uri": uri, "content_markdown": text.markdown, "status": "active",
           "collected_at": datetime.now(KST)}
    cut = Cut(tools.tokenizer, tools.max_tokens, await in_use(tools.conn))
    differs = set(split_articles(text.markdown)) ^ set(split_articles(before))
    return _Version(row, hashlib.sha256(body.raw).hexdigest(), len({heading for heading, _ in differs}), _chunks(row, cut))


async def _keep_raw(store: LawRawStore, doc_code: str, slot: Slot, body: LawBody) -> tuple[str, str]:
    """(판 이름, 주소). 넣다가 실패한 날 같은 이름으로 다른 글을 이미 썼으면 다음 번호를 씀: 한 번 쓴 원본은 바꾸지 않음."""
    revision = slot.revision
    while True:
        name = version_name(slot.entry, revision)
        if uri := await asyncio.to_thread(store.put_once, law_raw_key(doc_code, name, body.suffix), body.raw):
            return name, uri
        revision += 1


def _chunks(row: dict, cut: Cut) -> list[dict]:
    meta = {"doc_id": row["doc_code"], "title": row["title"], "doc_version": row["law_version"]}
    return [{"law_chunk_id": c.chunk_id, "law_version_id": row["law_version_id"], "doc_code": row["doc_code"], "chunk_index": i,
             "section_path": c.section_path, "content": c.content, "embed_text": c.embed_text}
            for i, c in enumerate(chunk_markdown(meta, row["content_markdown"], cut), 1)]
