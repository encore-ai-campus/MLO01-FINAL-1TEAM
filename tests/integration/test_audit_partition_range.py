"""보관 분기 범위 읽기(정책 설정화 계획 1.1 C2 · C6 · C7 · D1): `rag_app` 계정으로 v2.4 덤프의 실제 파티션 범위를 카탈로그에서 읽는다."""
import asyncio
from datetime import datetime

import asyncpg
import pytest
from test_api_rate_limits import isolated_db

from rag_shared.audit import RETENTION_TABLES, partition_ranges
from rag_shared.current_version import KST


def test_rag_app_reads_each_attached_regular_partition_without_default():
    async def run():
        async with isolated_db() as db:
            app = await asyncpg.connect(db.dsn("rag_app"))
            try:
                assert await app.fetchval("SELECT current_user") == "rag_app"
                got = {t: await partition_ranges(app, t) for t in RETENTION_TABLES}
                # 덤프의 정규 분기 세 개(2026 Q4 ~ 2027 Q2), 기본 파티션은 들지 않음
                q4, q1, q2, end = (datetime(*day, 9, tzinfo=KST) for day in ((2026, 10, 1), (2027, 1, 1), (2027, 4, 1), (2027, 7, 1)))
                want = [(q4, q1), (q1, q2), (q2, end)]
                assert got == {"auth_audit_log": want, "answer_feedback": want}
                await db.owner.execute("ALTER TABLE answer_feedback DETACH PARTITION answer_feedback_2027_q1")
                assert await partition_ranges(app, "answer_feedback") == [(q4, q1), (q2, end)]  # 떼어 낸 가운데 분기가 빠짐
                await db.owner.execute("ALTER TABLE answer_feedback DETACH PARTITION answer_feedback_2026_q4")
                assert await partition_ranges(app, "answer_feedback") == [(q2, end)]
                with pytest.raises(ValueError):
                    await partition_ranges(app, "user_account")
            finally:
                await app.close()
    asyncio.run(run())
