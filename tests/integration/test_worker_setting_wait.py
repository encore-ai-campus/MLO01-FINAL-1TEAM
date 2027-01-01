"""워커는 문서 작성 · 검수 정책 값이 틀려도 업로드를 잃지 않는다(실권한 PG 17 + RustFS).

정책은 검수 대기 판이 있는 문서에 검수 업로드가 또 올 때 읽힌다. 들고 있는 값이 없으면(막 켜진 워커) 시도 횟수를 쓰지 않고
대기로 돌리고, 고치면 처리한다. 들고 있으면 그 값으로 처리한다.
"""
import asyncio
import hashlib
import json
from uuid import UUID, uuid4

import pytest
from fakes import real_tokenizer_path
from integration_common import drop_setting_checks
from old_workflow_policy import DEFAULT_WORKFLOW_POLICY
from test_api_rate_limits import FIN, isolated_db, role_pool
from test_document_workflow_e2e import _md, _prepare_both
from test_ingest_reservation_recovery import rustfs
from test_pipeline_management import one, outcome
from test_pipeline_worker import CountingEmbedder

from rag_pipeline import worker
from rag_pipeline.intake_store import Job, PgIntake, Reservation
from rag_pipeline.storage import OriginalStore, S3Storage
from rag_shared.embed_tokens import load_tokenizer
from rag_shared.policy_settings.upload_review_permissions import DEFAULT_UPLOAD_REVIEW_PERMISSIONS

DOC = "IT-FIN-941"
SET_POLICY = ("INSERT INTO system_setting (setting_key, setting_value) VALUES ('upload_review_permissions', $1::jsonb)"
              " ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value, version = system_setting.version + 1")


@pytest.fixture(scope="module")
def tokenizer():
    return load_tokenizer(real_tokenizer_path())


async def _review_upload(pool, s3, raw: str, n: int) -> UUID:
    """같은 문서의 검수 업로드 하나(n 번째 본문)."""
    data = _md(DOC, body=f"## 제1조 (안내)\n{n}번째 업무 절차를 안내합니다.\n").encode()
    j = Job(str(uuid4()), str(FIN), DOC, f"s3://{raw}/{DOC}.md", None, hashlib.sha256(data).hexdigest(), str(uuid4()),
            trace_id=f"adm-{uuid4().hex}", requires_review=True)
    async with PgIntake(pool).upload_session(j.job_id) as session:
        await session.reserve(j.job_id, DOC, uploader=j.uploader, new_doc=n == 1, trace_id=j.trace_id,
                              reservation=Reservation(j.intake_id, "ojt_guide", [], requires_review=True))
        await session.prepare_put(j.job_id, j.sha256, len(data))
        result = await asyncio.to_thread(s3.put_object, Bucket=raw, Key=f"{DOC}.md", Body=data)
        j.object_version = result["VersionId"]
        await session.record_intake(j, source_type="ojt_guide", detail={}, ip=None)
    return UUID(j.job_id)


async def _run_due(owner, w, pool, job_id: UUID) -> None:
    await owner.execute("UPDATE pipeline_job SET next_run_at = now() WHERE job_id = $1", job_id)
    await one(w, pool)


def test_a_wrong_policy_never_exhausts_the_job_and_a_warm_worker_keeps_the_last_good_value(tokenizer):
    async def go(s3, raw):
        async with isolated_db() as db, role_pool(db, "rag_pipeline", max_size=3) as pool:
            owner = db.owner
            await _prepare_both(owner)
            await drop_setting_checks(owner, "upload_review_permissions")  # 틀린 값을 DB 에 직접 넣음
            w = worker.Worker(pool, OriginalStore(S3Storage(s3, raw)), CountingEmbedder(), tokenizer, retry_delays_s=(7, 11))
            await _run_due(owner, w, pool, await _review_upload(pool, s3, raw, 1))  # 검수 대기 판 하나(정책은 아직 안 읽음)
            await owner.execute(SET_POLICY, "[1, 2]")
            second = await _review_upload(pool, s3, raw, 2)
            for _ in range(4):  # 재시도 간격 수(2)보다 오래 틀려 있어도
                await _run_due(owner, w, pool, second)
                row = await owner.fetchrow("SELECT job_status, attempt_count, next_run_at - now() AS wait"
                                           " FROM pipeline_job WHERE job_id = $1", second)
                assert row is not None, dict(await outcome(owner, second))
                assert (row["job_status"], row["attempt_count"]) == ("pending", 0)  # 횟수를 쓰지 않음
                assert 9 < row["wait"].total_seconds() <= 11  # 마지막 간격으로 다시 봄
            allow = DEFAULT_UPLOAD_REVIEW_PERMISSIONS.model_dump(mode="json") | {"block_overwrite_pending_review": False}
            await owner.execute(SET_POLICY, json.dumps(allow))  # 고침
            await _run_due(owner, w, pool, second)
            assert (await outcome(owner, second))["outcome"] == "done"  # 고친 값(덮어쓰기 허용)으로 처리

            # 이제 들고 있는 값이 있음: 다시 틀려도 그 값으로 처리(같은 프로세스의 다른 워커도 같은 값을 씀)
            await owner.execute(SET_POLICY, "null")
            third = await _review_upload(pool, s3, raw, 3)
            await one(worker.Worker(pool, OriginalStore(S3Storage(s3, raw)), CountingEmbedder(), tokenizer, last_policy=w.last_policy), pool)
            done = await outcome(owner, third)
            assert done["outcome"] == "done"
            assert await owner.fetchval("SELECT version_status FROM document_version WHERE version_id = $1",
                                        done["version_id"]) == "pending_review"

    with rustfs() as fixture:
        asyncio.run(go(*fixture))


def test_the_old_row_decides_overwriting_until_the_new_setting_is_saved(tokenizer):
    """옛 이름으로 저장해 둔 회사(대기 판을 덮어씀)의 워커: 새 행이 생기기 전에는 옛 값대로, 생긴 다음 작업부터 새 값대로."""
    async def go(s3, raw):
        async with isolated_db() as db, role_pool(db, "rag_pipeline", max_size=3) as pool:
            owner = db.owner
            await _prepare_both(owner)
            old = DEFAULT_WORKFLOW_POLICY.model_dump(mode="json")
            old["upload"]["block_overwrite_pending_review"] = False
            await owner.execute("DELETE FROM system_setting WHERE setting_key = 'upload_review_permissions'")  # 시험 준비가 넣은 새 행
            await owner.execute("INSERT INTO system_setting (setting_key, setting_value) VALUES ('document_workflow_policy', $1::jsonb)", json.dumps(old))
            w = worker.Worker(pool, OriginalStore(S3Storage(s3, raw)), CountingEmbedder(), tokenizer)

            async def ends(n: int) -> tuple:
                job = await _review_upload(pool, s3, raw, n)
                await _run_due(owner, w, pool, job)
                done = await outcome(owner, job)
                return done["outcome"], done["result_code"]
            assert (await ends(1), await ends(2)) == (("done", None), ("done", None))
            statuses = "SELECT array_agg(version_status ORDER BY doc_version) FROM document_version WHERE doc_id = $1"
            assert await owner.fetchval(statuses, DOC) == ["rejected", "pending_review"]
            await owner.execute(SET_POLICY, DEFAULT_UPLOAD_REVIEW_PERMISSIONS.model_dump_json())
            assert await ends(3) == ("failed", "DATA:PENDING_REVIEW_EXISTS")
            assert await owner.fetchval(statuses, DOC) == ["rejected", "pending_review"]

    with rustfs() as fixture:
        asyncio.run(go(*fixture))
