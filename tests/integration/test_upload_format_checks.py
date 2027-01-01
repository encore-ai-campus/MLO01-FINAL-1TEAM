"""판의 경고 CHECK(증분 20261231_09, 꼴의 처음은 20261226_01)와 코드의 꼴(`convert.errors.NOTICE`)이 같은 판정인지."""
import asyncio
import re

import asyncpg
import pytest
from integration_common import FORMATS, MIGRATIONS
from test_api_rate_limits import isolated_db, role_pool

from rag_pipeline.convert.errors import IMPORT_NOTICES, NOTICE, NOTICES
from rag_shared.db_contract_v24 import FEATURES
from rag_shared.upload_formats import FORMATS as UPLOAD_FORMATS

GOOD = [f"WARN:CONVERT_{name}:{rest}" for name in sorted(NOTICES) for rest in ("1", "12:p3", "10:p1,p5-7,p300")] + ["WARN:SALARY_HIDDEN:1", "WARN:SALARY_LEFT:120", *IMPORT_NOTICES]
BAD = [
    "", "WARN:CONVERT_IMAGE", "WARN:CONVERT_IMAGE:", "WARN:CONVERT_IMAGE:0", "WARN:CONVERT_IMAGE:01", "WARN:CONVERT_IMAGE:-1", "WARN:CONVERT_IMAGE:١",
    "WARN:CONVERT_IMAGE:1:", "WARN:CONVERT_IMAGE:1:p", "WARN:CONVERT_IMAGE:1:p3,", "WARN:CONVERT_IMAGE:1:p3-", "WARN:CONVERT_IMAGE:1:p3, p4", "WARN:CONVERT_IMAGE:1:p３",
    "WARN:CONVERT_NOBODY:1", "WARN:CONVERT_image:1", "warn:CONVERT_IMAGE:1", " WARN:CONVERT_IMAGE:1", "WARN:CONVERT_IMAGE:1 ", "WARN:CONVERT_IMAGE:1\n",
    "\nWARN:CONVERT_IMAGE:1", "WARN:CONVERT_IMAGE:1\nWARN:CONVERT_TOC:1", "WARN:CONVERT_IMAGE:1:p3 홍길동", "WARN:PII_IN_HEADER:title:salary", "DATA:CONVERT_EMPTY",
    "WARN:SALARY_HIDDEN", "WARN:SALARY_HIDDEN:0", "WARN:SALARY_HIDDEN:1:p3", "WARN:CONVERT_SALARY_HIDDEN:1", "WARN:SALARY_TABLE_LEFT:1", "WARN:SALARY_HIDDEN:52,000,000", "WARN:SALARY_HIDDEN:1\nWARN:SALARY_HIDDEN:1", "WARN:IMAGE:1",
    "WARN:DEPT_OWNER_DIFF:1", "WARN:DEPT_OWNER_DIFF ", "WARN:DEPT_OWNER_DIFFER", "WARN:DEPT_OWNER_DIFF\nWARN:DEPT_OWNER_DIFF", "WARN:CHANGED",
]
INSERT = ("INSERT INTO document_version (doc_id, doc_version, raw_markdown, content_hash, source_format, convert_warnings)"
          " VALUES ('IT-FIN-700', 'v1.0', 'x', 'x', 'pdf', $1)")


def test_the_migration_lists_every_warning_and_format_of_the_code():
    since_scan = {"CHART_READ", "MAYBE_TABLE", "SCANNED_PAGE", "STAMP"}
    for name, listed in ((FORMATS, NOTICES - since_scan), ("20261231_06_document_entry", NOTICES - since_scan), ("20261231_09_scan", NOTICES)):
        sql = (MIGRATIONS / f"{name}.sql").read_text(encoding="utf-8")
        assert sorted("".join(re.findall(r"^ +'([A-Z_|]+)'$", sql, re.M)).split("|")) == sorted(listed)
    sql = (MIGRATIONS / f"{FORMATS}.sql").read_text(encoding="utf-8")
    assert {tuple(re.findall(r"'(\w+)'", group)) for group in re.findall(r"source_format IN \(([^)]*)\)", sql)} == {tuple(UPLOAD_FORMATS)}


def test_the_db_takes_the_warnings_the_code_makes_and_nothing_else():
    async def takes(conn, warnings) -> bool:
        tr = conn.transaction()
        await tr.start()
        try:
            await conn.execute(INSERT, warnings)
            return True
        except asyncpg.CheckViolationError as e:
            assert e.constraint_name == "chk_document_version_convert_warnings"
            return False
        finally:
            await tr.rollback()

    async def go():
        async with isolated_db() as db:
            await db.owner.execute("INSERT INTO document (doc_id, title, doc_type, dept_owner, security_level, allowed_depts)"
                                   " VALUES ('IT-FIN-700', 't', 'official_policy', 'FIN', 'B', '{FIN}')")
            for code in (*GOOD, *BAD):
                assert await takes(db.owner, [code]) is (NOTICE.fullmatch(code) is not None), code
                assert await takes(db.owner, [GOOD[0], code]) is (NOTICE.fullmatch(code) is not None), code
            assert all(NOTICE.fullmatch(code) for code in GOOD) and not any(NOTICE.fullmatch(code) for code in BAD)
            assert await takes(db.owner, []) and await takes(db.owner, GOOD)
            for broken in ([None], [GOOD[0], None], [[GOOD[0]]], [[GOOD[0]], [GOOD[1]]]):
                assert not await takes(db.owner, broken), broken
    asyncio.run(go())


@pytest.mark.parametrize("role", ["rag_app", "rag_pipeline"])
def test_the_image_check_tells_whether_the_increment_is_there(role):
    """기동 확인 `upload-formats`: 증분이 없으면 거짓이라 기능 이름을 대고 멈추고(`verify_v24`), 있으면 지나감."""
    async def go():
        for increments, there in ((("20261209_03_settings",), False), (None, True)):
            async with isolated_db(*([increments] if increments else [])) as db, role_pool(db, role) as pool:
                assert await pool.fetchval(FEATURES["upload-formats"][role]) is there
    asyncio.run(go())
