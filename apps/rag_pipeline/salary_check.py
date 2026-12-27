"""저장된 판에 특정 사람의 급여가 남았는지 봄: `python -m rag_pipeline.salary_check`.

가리기는 문서가 들어올 때 한 번이라, 규칙이 늘기 전에 들어온 판에는 남아 있을 수 있음. 읽기만 하고 문서 번호와 판만 알림(값과 글은 내지 않음).
현행 판은 같은 파일을 다시 올리면 가린 새 판이 됨. 지난 판의 글은 그대로 남음.
"""
import asyncio
import sys
from collections.abc import AsyncIterator
from uuid import UUID

import asyncpg

from rag_pipeline.config import Config
from rag_shared.cleanse import mask_pii
from rag_shared.version_header import body_of

PAGE = 200
NEXT_SQL = """
SELECT v.version_id, v.doc_id, v.doc_version, v.raw_markdown, v.version_id = d.current_version_id AS is_current
FROM document_version v JOIN document d ON d.doc_id = v.doc_id
WHERE v.version_id > $1 ORDER BY v.version_id LIMIT $2
"""


async def versions_with_pay(conn) -> AsyncIterator[tuple[str, str, bool]]:
    """(문서 번호, 판, 현행인지)."""
    after = UUID(int=0)
    while rows := await conn.fetch(NEXT_SQL, after, PAGE):
        for row in filter(_has_pay, rows):
            yield row["doc_id"], row["doc_version"], bool(row["is_current"])
        after = rows[-1]["version_id"]


def _has_pay(row) -> bool:
    _, counts = mask_pii(body_of(row["raw_markdown"] or ""), ["salary"])
    return bool(counts["salary"])


async def main() -> int:
    conn = await asyncpg.connect(Config.from_env().database_url, server_settings={"default_transaction_read_only": "on"})
    try:
        found = sorted([row async for row in versions_with_pay(conn)])
    finally:
        await conn.close()
    for doc_id, doc_version, is_current in found:
        print(f"{doc_id} {doc_version} {'현행' if is_current else '지난 판이나 대기 판'}")
    print(f"급여가 남은 판 {len(found)}개. 현행 판은 같은 파일을 다시 올리면 가려집니다" if found else "급여가 남은 판이 없습니다")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
