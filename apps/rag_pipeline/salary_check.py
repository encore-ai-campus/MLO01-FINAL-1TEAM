"""저장된 판에 급여로 보이는 금액이 남았는지 봄: `python -m rag_pipeline.salary_check`.

찾기는 문서가 들어올 때 한 번이라, 규칙이 늘기 전에 들어온 판에는 남아 있을 수 있음. 검수자가 두기로 하고 승인한 판도 나옴. 읽기만 하고 문서 번호와 판만 알림(값과 글은 내지 않음).
`급여가 남음` 은 특정 사람의 급여이고, 금액을 뺀 글로 고쳐 다시 올려야 현행에서 사라짐. `확인 필요` 는 급여인지 누구의 것인지 규칙으로 알 수 없는 금액이라 사람이 봄. 지난 판의 글은 그대로 남음.
"""
import asyncio
import sys
from collections.abc import AsyncIterator
from uuid import UUID

import asyncpg

from rag_pipeline.config import Config
from rag_pipeline.document_pii import look, staff_of
from rag_shared.person_names import Staff
from rag_shared.policy_settings import read_policy
from rag_shared.policy_settings.input_pii_policy import InputPiiPolicy
from rag_shared.salary import SALARY_NOTICES
from rag_shared.version_header import body_of, own_header

PAGE = 200
NEXT_SQL = """
SELECT v.version_id, v.doc_id, d.title, v.doc_version, v.raw_markdown, v.version_id = d.current_version_id AS is_current
FROM document_version v JOIN document d ON d.doc_id = v.doc_id
WHERE v.version_id > $1 ORDER BY v.version_id LIMIT $2
"""


async def versions_with_pay(conn) -> AsyncIterator[tuple[str, str, str, str]]:
    """(문서 번호, 판, 현행인지, 급여가 남았는지 확인할 것인지)."""
    after, policy, staff = UUID(int=0), await read_policy(conn, "input_pii_policy"), await staff_of(conn)
    while rows := await conn.fetch(NEXT_SQL, after, PAGE):
        for row, found in ((row, found) for row in rows if (found := _found(row, policy, staff))):
            yield row["doc_id"], row["doc_version"], "현행" if row["is_current"] else "지난 판이나 대기 판", found
        after = rows[-1]["version_id"]


def _found(row, policy: InputPiiPolicy, staff: Staff) -> str | None:
    title = own_header(row["raw_markdown"], row["doc_id"]).get("title") or row["title"]
    told = {warning.split(":")[1] for warning in look({"title": title}, body_of(row["raw_markdown"] or ""), policy, staff).warnings}
    return next((what for name, what in zip(SALARY_NOTICES, ("급여가 남음", "확인 필요")) if name in told), None)


async def main() -> int:
    conn = await asyncpg.connect(Config.from_env().database_url, server_settings={"default_transaction_read_only": "on"})
    try:
        found = sorted([row async for row in versions_with_pay(conn)])
    finally:
        await conn.close()
    for line in found:
        print(" ".join(line))
    print(f"급여로 보이는 금액이 있는 판 {len(found)}개. `급여가 남음` 인 현행 판은 금액을 뺀 글로 고쳐 다시 올립니다(같은 파일은 건너뜁니다)" if found else "급여로 보이는 금액이 있는 판이 없습니다")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
