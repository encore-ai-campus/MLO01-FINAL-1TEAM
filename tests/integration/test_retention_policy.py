"""보관 기간 설정화(증분 20261223_01): 기본값이면 증분 전과 같은 행을 고름."""
import asyncio

import asyncpg
from integration_common import apply_increment
from test_api_rate_limits import isolated_db

RETENTION = "20261223_01_retention_policy"
BEFORE_RETENTION = (
    "20261208_03_api_rate_limits", "20261208_01_ingest_reservation_recovery", "20261208_04_pipeline_intake_audit",
    "20261209_03_settings", "20261210_01_document_workflow_review", "20261220_01_ingest_accepted_scope",
    "20261220_02_audit_policy_ojt_actions",
)
QUARTER_SQL = """
SELECT to_char(q AT TIME ZONE 'UTC', 'YYYY') || '_q' || to_char(q AT TIME ZONE 'UTC', 'Q')
FROM (SELECT date_trunc('quarter', NOW(), 'UTC') - make_interval(months => $1 * 3) AS q) s
"""
# 문서 넷: 판 수 · 나이가 5판 · 3년 경계를 넘나들고, 보관 고정 없음 · 퇴사자 가림 · 반려 · 현행 없음이 섞임
FIXTURE_SQL = """
INSERT INTO document (doc_id, title, doc_type, dept_owner, security_level, allowed_depts)
SELECT d, d, 'official_policy', 'HR', 'C', ARRAY['ALL_EMP'] FROM unnest(ARRAY['ret-a', 'ret-b', 'ret-c', 'ret-d']) d;
INSERT INTO document_version (doc_id, doc_version, raw_markdown, content_hash, version_status, created_at,
                              chunk_archive_uri, chunk_archive_version_id, chunk_archive_sha256, pii_purged_at)
SELECT doc, 'v' || n, 'x', doc || n, status, NOW() - make_interval(months => age),
       CASE WHEN pinned THEN 's3://archive/' || doc || n END, CASE WHEN pinned THEN 'o' || n END,
       CASE WHEN pinned THEN repeat('a', 64) END, CASE WHEN pii THEN NOW() END
FROM (
    SELECT 'ret-a' doc, n, CASE WHEN n = 11 THEN 'active' ELSE 'archived' END status, (11 - n) * 7 age, true pinned, false pii
    FROM generate_series(1, 11) n
    UNION ALL SELECT 'ret-b', n, 'archived', 60, true, false FROM generate_series(1, 3) n
    UNION ALL SELECT 'ret-c', n, CASE n WHEN 9 THEN 'active' WHEN 8 THEN 'rejected' ELSE 'archived' END, 50,
                     n NOT IN (2, 8), n = 1 FROM generate_series(1, 9) n
    UNION ALL SELECT 'ret-d', n, 'archived', 48, true, false FROM generate_series(1, 7) n
) f;
UPDATE document d SET current_version_id = v.version_id FROM document_version v
WHERE v.doc_id = d.doc_id AND v.version_status = 'active';
INSERT INTO chunk_history (chunk_id, doc_id, version_id, chunk_index, section_path, content, tsv, embedding)
SELECT doc_id || '::' || doc_version, doc_id, version_id, 1, 's', 'c', to_tsvector('simple', 'c'),
       ('[' || repeat('0,', 1023) || '0]')::halfvec
FROM document_version WHERE doc_id LIKE 'ret-%' AND version_status <> 'active';
INSERT INTO pipeline_checkpoint (pipeline_name, metadata_json)
SELECT 'parquet_archive_auth_audit_log_' || to_char(q AT TIME ZONE 'UTC', 'YYYY') || '_q' || to_char(q AT TIME ZONE 'UTC', 'Q'),
       '{"row_count_verified": true}'
FROM (SELECT date_trunc('quarter', NOW(), 'UTC') - make_interval(months => n * 3) q FROM generate_series(1, 8) n) s
ON CONFLICT DO NOTHING;
"""


async def picks(conn) -> tuple[dict, list, list]:
    """정리 함수 둘이 고르는 것(되돌림): 문서마다 지운 수, 남은 조각, 1~8분기 전 분리 판정."""
    tr = conn.transaction()
    await tr.start()
    try:
        deleted = {d: await conn.fetchval("SELECT fn_purge_doc_chunks($1)", d) for d in ("ret-a", "ret-b", "ret-c", "ret-d")}
        left = [r[0] for r in await conn.fetch("SELECT chunk_id FROM chunk_history WHERE doc_id LIKE 'ret-%' ORDER BY 1")]
        detach = []
        for back in range(1, 9):
            label = await conn.fetchval(QUARTER_SQL, back)
            try:
                async with conn.transaction():
                    detach.append((back, (await conn.fetchval(
                        "SELECT fn_detach_archived_partition('auth_audit_log', $1)", label)).split(":")[0]))
            except asyncpg.RaiseError as e:
                detach.append((back, str(e)))
        return deleted, left, detach
    finally:
        await tr.rollback()


def test_default_retention_picks_the_same_rows_as_before_the_increment():
    async def go():
        async with isolated_db(increments=BEFORE_RETENTION) as db:
            await db.owner.execute(FIXTURE_SQL)
            before = await picks(db.owner)
            assert await apply_increment(db.owner, RETENTION)
            assert not await db.owner.fetchval("SELECT count(*) FROM system_setting WHERE setting_key = 'retention_policy'")
            missing = await picks(db.owner)  # 증분은 행을 넣지 않음: 행 없음 = 기본값
            await db.owner.execute("INSERT INTO system_setting (setting_key, setting_value) VALUES ('retention_policy',"
                                   " '{\"chunk_keep_versions\": 5, \"chunk_keep_years\": 3, \"audit_db_keep_quarters\": 4,"
                                   " \"job_result_keep_days\": 90}')")
            saved = await picks(db.owner)  # 기본값을 저장한 행(정본 init_v2.5 로 새로 만든 DB 의 시드와 같음)
        assert before == missing == saved
        deleted, left, detach = before
        # 헛돌지 않음: 5판 · 3년 밖 보관 고정 판만, 반려는 늘. ret-a 는 v1~v5(4~6년 전, 최근 5판 밖) 다섯 판
        assert deleted == {"ret-a": 5, "ret-b": 0, "ret-c": 1, "ret-d": 2}  # ret-c 는 반려 한 판뿐
        assert "ret-c::v1" in left and "ret-c::v2" in left and "ret-c::v8" not in left  # 가림 · 보관 고정 없음은 남음
        assert [b for b, r in detach if "최근 4분기" in r] == [1, 2, 3, 4]
        assert [b for b, r in detach if r in ("DETACHED", "ALREADY_ABSENT")] == [5, 6, 7, 8]

    asyncio.run(go())
