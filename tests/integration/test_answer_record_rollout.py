"""증분 20261226_04 를 넣고 빼는 차례(계획 8.1): PIPE 의 감사 가드 확인과 업로드 감사가 단계마다 되는지. 실제 `rag_pipeline` 권한."""
import asyncio

import pytest
from integration_common import INCREMENTS, MIGRATIONS, apply_increment
from test_api_rate_limits import isolated_db, role_pool

from rag_shared.db_contract_v24 import FEATURES

NAME = "20261226_04_answer_record"
ROLLBACK = MIGRATIONS.parents[1] / "proposals" / "v2.4" / "answer-record.rollback.sql"
BEFORE = tuple(name for name in INCREMENTS if name not in (NAME, "20261231_07_answer_llm_version", "20261231_11_index_profile", "20261227_06_doc_align", "20261208_02_document_archive_pin", "20261209_01_review_task_update_grant",
                                                         "20261209_02_pipeline_job_result_select_grant", "20261221_01_rag_app_feedback_ontology_update"))


@pytest.mark.parametrize("again", [False, True])
def test_pipe_starts_and_audits_uploads_before_with_and_after_the_increment(again):
    async def run():
        async with isolated_db(BEFORE) as db, role_pool(db, "rag_pipeline", max_size=1) as pipe:
            async def works():
                assert await pipe.fetchval(FEATURES["pipe-guards"]["rag_pipeline"]) is True
                async with pipe.acquire() as conn:
                    for action in ("doc_upload", "acl_denied", "builder_publish", "doc_expire"):  # 가드가 다른 계정의 함수 권한에 걸리지 않음
                        await conn.execute("INSERT INTO auth_audit_log (action, detail_json) VALUES ($1, '{}')", action)
            await works()
            await apply_increment(db.owner, NAME)
            await works()
            if again:  # 되풀이해 넣어도 같음
                await db.owner.execute(f"BEGIN; SET LOCAL ROLE rag_db_migrator; {(MIGRATIONS / f'{NAME}.sql').read_text(encoding='utf-8')} COMMIT")
                await works()
            await db.owner.execute(f"BEGIN; SET LOCAL ROLE rag_db_migrator; {ROLLBACK.read_text(encoding='utf-8')} COMMIT")
            await works()
            await apply_increment(db.owner, NAME)
            await works()
    asyncio.run(run())
