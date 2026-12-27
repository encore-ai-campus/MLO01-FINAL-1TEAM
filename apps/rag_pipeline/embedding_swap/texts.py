"""조각이 있는 판을 차례대로 넘기며 읽음. 백업 · 길이 재기 · 다시 쓰기가 같은 차례를 씀: 백업 파일과 DB 를 나란히 읽을 수 있음.

차례는 판의 번호(UUID) 순이고, 청크가 `chunk` 와 `chunk_history` 사이를 옮겨도 판의 자리는 그대로임.
"""
import struct
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from rag_shared.embedding import EMBED_DIM, embed_text, version_embed_text
from rag_shared.version_header import header_or_empty

KINDS = ("documents", "laws")
FIRST = "00000000-0000-0000-0000-000000000000"
PAGE = 20  # 한 트랜잭션에 쓰는 판의 수. 그동안 그 문서들의 관리 화면 수정이 기다림
VERSION_SQL = {
    "documents": """
SELECT v.version_id::text AS id, v.doc_id AS name, d.title, v.pii_purged_at, v.raw_markdown
FROM document_version v JOIN document d ON d.doc_id = v.doc_id""",
    "laws": "SELECT v.law_version_id::text AS id, v.doc_code AS name, v.title FROM law_reference v",
}
PAGE_SQL = {
    "documents": f"""{VERSION_SQL["documents"]}
WHERE v.version_id > $1::uuid AND (EXISTS (SELECT FROM chunk c WHERE c.version_id = v.version_id)
                                   OR EXISTS (SELECT FROM chunk_history c WHERE c.version_id = v.version_id))
ORDER BY v.version_id LIMIT $2""",
    "laws": f"""{VERSION_SQL["laws"]}
WHERE v.law_version_id > $1::uuid AND EXISTS (SELECT FROM law_chunk c WHERE c.law_version_id = v.law_version_id)
ORDER BY v.law_version_id LIMIT $2""",
}
CHUNKS_SQL = {
    "documents": """
SELECT version_id::text AS version_id, chunk_id, section_path, content{more} FROM chunk WHERE version_id = ANY($1::uuid[])
UNION ALL
SELECT version_id::text, chunk_id, section_path, content{more} FROM chunk_history WHERE version_id = ANY($1::uuid[])
ORDER BY 1, 2""",
    "laws": """
SELECT law_version_id::text AS version_id, law_chunk_id AS chunk_id, section_path, content{more} FROM law_chunk
WHERE law_version_id = ANY($1::uuid[]) ORDER BY 1, 2""",
}
COUNT_SQL = "SELECT (SELECT count(*) FROM chunk) + (SELECT count(*) FROM chunk_history) + (SELECT count(*) FROM law_chunk)"
_HALFVEC = struct.Struct(f">HH{EMBED_DIM}e")  # PostgreSQL 의 halfvec 를 이진으로 주고받는 꼴: 차원, 0, 16비트 실수들


@dataclass(frozen=True)
class Version:
    """조각이 있는 판 하나. `name` 은 문서 번호나 법령 코드."""
    id: str
    name: str
    head: Mapping[str, Any] | None  # 문서 판의 머리말. 법령은 None
    title: str
    purged_at: datetime | None = None

    def text(self, chunk: Mapping[str, Any]) -> str:
        if self.head is None:  # 법령은 장이 없음(3.2). 옛 번호의 팩이 적었던 장은 DB 에 없어 다시 만들 수 없음
            return embed_text(self.title, None, None, chunk["section_path"], chunk["content"])
        return version_embed_text(self.head, chunk["section_path"], chunk["content"])


@dataclass(frozen=True)
class Page:
    versions: Sequence[Version]
    chunks: Sequence[Mapping[str, Any]]

    def texts(self) -> list[tuple[Version, str, str]]:
        """(판, 조각 번호, 임베딩 입력)."""
        of = {version.id: version for version in self.versions}
        return [(of[c["version_id"]], c["chunk_id"], of[c["version_id"]].text(c)) for c in self.chunks]


def _version(row: Mapping[str, Any], kind: str) -> Version:
    if kind == "laws":
        return Version(row["id"], row["name"], None, row["title"])
    head = header_or_empty(row["raw_markdown"] or "")
    return Version(row["id"], row["name"], head if head.get("title") else {**head, "title": row["title"]}, row["title"], row["pii_purged_at"])


async def pages(conn, kind: str, after: str | None = None, *, vectors: bool = False) -> AsyncIterator[Page]:
    """`after` 다음 판부터 끝까지. `vectors` 면 조각에 저장된 벡터(`embedding`)도."""
    sql = CHUNKS_SQL[kind].format(more=", embedding" if vectors else "")
    while rows := await conn.fetch(PAGE_SQL[kind], after or FIRST, PAGE):
        after = rows[-1]["id"]
        yield Page([_version(row, kind) for row in rows], await conn.fetch(sql, [row["id"] for row in rows]))


async def versions_of(conn, kind: str, ids: Sequence[str]) -> dict[str, Version]:
    column = "law_version_id" if kind == "laws" else "version_id"
    rows = await conn.fetch(f"{VERSION_SQL[kind]} WHERE v.{column} = ANY($1::uuid[])", ids)
    return {row["id"]: _version(row, kind) for row in rows}


async def use_binary_vectors(conn) -> None:
    """이 연결에서 halfvec 를 이진 그대로 주고받음: 백업에서 되돌린 값이 앞과 바이트로 같음."""
    await conn.set_type_codec("halfvec", schema="public", encoder=bytes, decoder=bytes, format="binary")


def pack_vector(values: Sequence[float]) -> bytes:
    return _HALFVEC.pack(EMBED_DIM, 0, *values)


def unpack_vector(raw: bytes) -> tuple[float, ...]:
    return _HALFVEC.unpack(raw)[2:]
