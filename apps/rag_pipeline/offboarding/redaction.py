"""퇴사자 폐기의 DB 쪽: 판 하나의 글 · 조각 · 제목 · 출처를 가리고 색인과 벡터를 다시 만듦(경계 계약 5.5, 16차 245줄).

가린 글과 벡터를 먼저 계산하고, 그 뒤에 문서를 잠그고 읽은 것이 그대로인지 본 다음 씀: 임베딩 서버를 부르는 동안 업로드 · 승인을 막지 않음.
본문 · 조각을 고치는 것은 DB 함수 셋뿐이고, 판 함수가 감사 `doc_expire`(`trigger = offboarding_pii_redact`)를 함께 남김.
"""
import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from uuid import UUID

from rag_pipeline import document_pii
from rag_pipeline.index_dictionary import IndexDictionary, lock_dictionary, version_index_inputs
from rag_pipeline.offboarding.items import Item
from rag_pipeline.offboarding.values import Finder, redacted_hash
from rag_pipeline.retag_sql import doc_update
from rag_shared.account_state import lock_accounts
from rag_shared.embedding import embed_text
from rag_shared.policy_settings import read_policy
from rag_shared.source_check import TITLE_MAX
from rag_shared.tokenize import tsv_source
from rag_shared.version_header import header_or_empty

SOURCE_ORG_MAX = 128  # document_version.source_org 의 길이
RETRIES = 3  # 계산하는 사이에 판이 바뀌면 다시 계산하는 수
TABLES = ("chunk", "chunk_history")

VERSION_SQL = """
SELECT v.raw_markdown, v.source_org, v.source_url, v.version_status, d.title, d.knowledge_pack, d.allowed_depts, d.security_level
FROM document_version v JOIN document d ON d.doc_id = v.doc_id WHERE v.version_id = $1
"""
CHUNKS_SQL = " UNION ALL ".join(f"SELECT chunk_id, section_path, content FROM {table} WHERE version_id = $1" for table in TABLES)
LOCK_SQL = "SELECT FROM document WHERE doc_id = $1 FOR UPDATE"
VERSION_FUNCTION = "SELECT public.fn_redact_offboarded_version($1, $2, $3, $4)"
CHUNK_FUNCTION = """
SELECT public.fn_redact_offboarded_chunk($1::varchar, $2, to_tsvector('simple', $3), coalesce($4::text::halfvec,
    (SELECT embedding FROM chunk WHERE chunk_id = $1::varchar), (SELECT embedding FROM chunk_history WHERE chunk_id = $1::varchar)))
"""
SECTION_FUNCTION = "SELECT public.fn_redact_offboarded_section($1, $2)"
TITLE_SQL = "UPDATE document SET title = $2 WHERE doc_id = $1"
# 보관본도 지우므로 고정 셋을 비움: 남은 조각은 DB 의 것만
SOURCE_SQL = """
UPDATE document_version SET source_org = $2, source_url = $3,
    chunk_archive_uri = NULL, chunk_archive_version_id = NULL, chunk_archive_sha256 = NULL WHERE version_id = $1
"""

Embed = Callable[[Sequence[str]], Awaitable[list[list[float]]]]


class VersionMoved(Exception):
    """계산하는 사이에 판이나 조각이 바뀜."""


@dataclass(frozen=True)
class Redactor:
    """무엇으로 가릴지. `reason` 은 감사에 남는 글이고 누구 때문인지는 적지 않음."""
    finder: Finder
    embed: Embed
    reason: str
    before_writing: Callable[[], Awaitable[None]] | None = None


@dataclass(frozen=True)
class VersionText:
    """DB 에 있는 판 하나의 글 전부."""
    row: Mapping
    chunks: tuple[tuple[str, str, str], ...]  # 번호, 절 이름, 글

    @classmethod
    async def read(cls, conn, version_id: UUID) -> "VersionText":
        rows = await conn.fetch(CHUNKS_SQL, version_id)
        return cls(dict(await conn.fetchrow(VERSION_SQL, version_id)), tuple(sorted(tuple(row) for row in rows)))

    def texts(self) -> list[str | None]:
        """이 판의 글. 문서 제목은 뺌: 현행 판의 머리말에서 온 것이라, 넣으면 값이 없는 다른 판의 원본까지 지움."""
        pieces = [text for _, section, content in self.chunks for text in (section, content)]
        return [self.row["raw_markdown"], self.row["source_org"], self.row["source_url"], *pieces]


@dataclass(frozen=True)
class _Chunk:
    """가린 뒤의 조각."""
    chunk_id: str
    section: str
    content: str
    new_section: bool
    text: str  # 임베딩에 넣을 글
    new_text: bool  # 벡터를 다시 계산함


@dataclass(frozen=True)
class _Plan:
    reason: str
    raw: str
    title: str
    source_org: str | None
    source_url: str | None
    chunks: tuple[_Chunk, ...]  # 고칠 조각만
    before_writing: Callable[[], Awaitable[None]] | None = None
    vectors: dict[str, list[float]] = field(default_factory=dict)  # 임베딩에 넣은 글 → 벡터


def _embed_input(head: Mapping, section: str, content: str) -> str:
    return embed_text(head.get("title") or "", head.get("chapter_id"), head.get("chapter_name"), section, content)


def _plan(text: VersionText, how: Redactor) -> _Plan:
    finder, row, chunks = how.finder, text.row, []
    raw = finder.redact_version(row["raw_markdown"])
    old, new = header_or_empty(row["raw_markdown"]), header_or_empty(raw)
    title, source_org, source_url = (finder.redact(row[key] or "") for key in ("title", "source_org", "source_url"))
    title = title[:TITLE_MAX]
    retitled = version_index_inputs(old, row)[0] != version_index_inputs(new, row | {"title": title})[0]
    for chunk_id, old_section, old_content in text.chunks:
        section, content = finder.redact(old_section), finder.redact(old_content)
        embedded = _embed_input(new, section, content)
        chunk = _Chunk(chunk_id, section, content, section != old_section, embedded, embedded != _embed_input(old, old_section, old_content))
        if chunk.new_text or retitled:
            chunks.append(chunk)
    return _Plan(how.reason, raw, title, source_org[:SOURCE_ORG_MAX] or None, source_url or None, tuple(chunks), how.before_writing)


async def _write_chunks(conn, text: VersionText, plan: _Plan) -> None:
    dictionary = await IndexDictionary.load(conn)
    title, acl = version_index_inputs(header_or_empty(plan.raw), text.row | {"title": plan.title}, pending=text.row["version_status"] == "pending_review")
    items = []
    for chunk in plan.chunks:
        source = tsv_source(title, chunk.section, chunk.content)
        items.append({"id": chunk.chunk_id, "source": source, "concepts": dictionary.concepts(source, *acl)})
        vector = json.dumps(plan.vectors[chunk.text]) if chunk.new_text else None
        await conn.execute(CHUNK_FUNCTION, chunk.chunk_id, chunk.content, source, vector)
        if chunk.new_section:
            await conn.execute(SECTION_FUNCTION, chunk.chunk_id, chunk.section)
    for table in TABLES:  # 가린 글에서 사라진 용어
        await conn.execute(doc_update(table), json.dumps(items), dictionary.version)


async def _write(conn, item: Item, text: VersionText, plan: _Plan) -> None:
    """부르는 쪽 트랜잭션 안에서. 잠그는 차례는 계정 → 사전 → 문서."""
    if plan.before_writing is not None:
        await lock_accounts(conn)
        await plan.before_writing()
    await lock_dictionary(conn)
    await conn.execute(LOCK_SQL, item.doc_id)
    if await VersionText.read(conn, item.version_id) != text:
        raise VersionMoved
    # 글이 그대로면 해시도 그대로: 같은 원본을 다시 올린 것은 바뀐 것이 없는 업로드로 끝남
    new_hash = redacted_hash(plan.raw) if plan.raw != text.row["raw_markdown"] else None
    await conn.execute(VERSION_FUNCTION, item.version_id, plan.raw, new_hash, plan.reason)
    if new_hash is not None and text.row["version_status"] == "pending_review":  # 걸린 자리는 글이 바뀔 때 DB 트리거가 지움(증분 20261231_12)
        policy, staff = await read_policy(conn, "input_pii_policy"), await document_pii.staff_of(conn)
        await document_pii.save(conn, item.version_id, plan.raw, document_pii.look_again(plan.raw, policy, staff))
    if plan.chunks:
        await _write_chunks(conn, text, plan)
    if plan.title != text.row["title"]:
        await conn.execute(TITLE_SQL, item.doc_id, plan.title)
    await conn.execute(SOURCE_SQL, item.version_id, plan.source_org, plan.source_url)


async def _redact(conn, item: Item, how: Redactor) -> None:
    text = await VersionText.read(conn, item.version_id)
    plan = _plan(text, how)
    todo = list(dict.fromkeys(chunk.text for chunk in plan.chunks if chunk.new_text))
    plan.vectors.update(zip(todo, await how.embed(todo), strict=True))
    async with conn.transaction():
        await _write(conn, item, text, plan)


async def redact_in_database(conn, item: Item, how: Redactor) -> None:
    """값이 DB 의 글에 없어도 폐기한 판으로 적음(`pii_purged_at`): 남은 원본이나 보관본에서 다시 만들지 않게."""
    for _ in range(RETRIES - 1):
        with suppress(VersionMoved):
            return await _redact(conn, item, how)
    await _redact(conn, item, how)
