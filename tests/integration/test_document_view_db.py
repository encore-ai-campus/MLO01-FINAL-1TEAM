"""볼 수 있나의 SQL 이 실제 DB 에서 고르는 문서가 기획 원문의 표(`permission_table`)와 같은지."""
import asyncio

from permission_table import DOCUMENTS, NOTHING, VIEW, WHAT, opened, requester
from test_api_documents_admin import _insert_doc, _insert_ver
from test_api_rate_limits import isolated_db

from readers import default_reader
from rag_shared.policy.document_view import can_view, not_view_sql, view_sql
from rag_shared.policy.permission import granted
from rag_shared.policy.permission_sql import any_of, visible_clauses
from rag_shared.policy.protection import Gate
from rag_shared.policy_settings.document_permissions import DEFAULT_DOCUMENT_PERMISSIONS
from rag_shared.policy_settings.upload_review_permissions import DEFAULT_UPLOAD_REVIEW_PERMISSIONS
from rag_shared.sql import Sql, render

CELL_OF = {f"TBL-{n:02d}": cell for n, cell in enumerate(DOCUMENTS)}


async def seed(conn) -> None:
    for doc, (owner, depts, level) in zip(CELL_OF, DOCUMENTS.values(), strict=True):
        await _insert_doc(conn, doc, doc, dept=owner, level=level, allowed=depts)
        await _insert_ver(conn, doc, "v1.0", "active", current=True)


async def picked(conn, where: Sql) -> set[tuple[str, str]]:
    sql, args = render("SELECT d.doc_id FROM document d WHERE d.doc_id LIKE 'TBL-%' AND {where}", where=where)
    return {CELL_OF[row["doc_id"]] for row in await conn.fetch(sql, *args)}


def test_who_views_which_document():
    async def run():
        async with isolated_db() as db:
            await seed(db.owner)
            for who, row in VIEW.items():
                v = default_reader(requester(who)).view
                py_opened = {cell for cell, (_, depts, level) in DOCUMENTS.items()
                             if can_view(v, {"security_level": level, "allowed_depts": depts, "doc_type": "official_policy"})}
                assert await picked(db.owner, view_sql(v)) == py_opened == opened(row), who
                assert await picked(db.owner, not_view_sql(v)) == DOCUMENTS.keys() - opened(row), who
    asyncio.run(run())


def test_the_management_and_review_lists():
    """목록의 SQL. 문서 하나를 물은 답은 같은 표를 `unit/test_document_view` 가 봄."""
    manage, review = WHAT["browse", "extend", "expire", "verify", "abandon", "unpublish"], WHAT["approve", "reject"]

    async def run():
        async with isolated_db() as db:
            await seed(db.owner)
            for who in (who for who in VIEW if not who.startswith("겸직")):
                for rules, rows, gate in ((DEFAULT_DOCUMENT_PERMISSIONS.rules, manage, Gate.RECORD), (DEFAULT_UPLOAD_REVIEW_PERMISSIONS.review_rules, review, Gate.REVIEW)):
                    found = any_of(visible_clauses(granted(default_reader(requester(who)), rules), gate=gate))
                    assert await picked(db.owner, found) == opened(rows.get(who, NOTHING)), who
    asyncio.run(run())
