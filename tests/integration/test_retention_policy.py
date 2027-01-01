"""보관 기간 설정화(증분 20261223_01): 기본값이면 증분 전과 같은 행을 고름, 설정 모델과 DB 함수의 범위 · 기본이 같음,
정책 API 는 네 칸이 다 있어야 저장하고 DB 함수가 그 값을 씀."""
import asyncio
import json
import re

import asyncpg
import pytest
from integration_common import apply_increment
from quarters_common import change_functions
from test_api_policy_settings import POLICIES_URL, _policy_audits, _resolver
from test_api_rate_limits import http, isolated_db
from test_api_settings import ADMIN_ID, _base_app_env, _seed_base

from rag_api import main as api_main
from rag_shared.policy_settings import DEFAULTS
from rag_shared.policy_settings.retention_policy import RetentionPolicy

RETENTION = "20261223_01_retention_policy"
BEFORE_RETENTION = (
    "20261208_03_api_rate_limits", "20261208_01_ingest_reservation_recovery", "20261208_04_pipeline_intake_audit",
    "20261209_03_settings", "20261210_01_document_workflow_review", "20261220_01_ingest_accepted_scope",
    "20261220_02_audit_policy_ojt_actions",
)
# 몇 분기 앞의 이름. 떼는 함수가 쓰는 시간대로 셈: 증분 20261228_01 앞의 DB 는 UTC, 뒤는 한국 시각
QUARTER_SQL = """
SELECT to_char(date_trunc('quarter', NOW() AT TIME ZONE CASE WHEN prosrc LIKE '%Asia/Seoul%' THEN 'Asia/Seoul' ELSE 'UTC' END)
               - make_interval(months => $1 * 3), 'YYYY"_q"Q')
FROM pg_proc WHERE oid = 'public.fn_detach_archived_partition(text, text)'::regprocedure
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
SELECT 'parquet_archive_auth_audit_log_' || to_char(NOW() - make_interval(months => n * 3), 'YYYY"_q"Q'), '{"row_count_verified": true}'
FROM generate_series(0, 9) n  -- 어느 시간대로 세든 1 ~ 8분기 앞이 듦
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


@pytest.mark.parametrize("now", ["2026-12-31 23:59+09", "2027-01-01 03:00+09", "2027-01-01 09:00+09"])
@pytest.mark.parametrize("increments", [(BEFORE_RETENTION + (RETENTION,),), ()], ids=["utc", "seoul"])
def test_the_quarter_names_of_this_file_hold_in_the_first_hours_of_a_year(increments, now):
    async def go():
        fixed = f"'{now}'::timestamptz"
        async with isolated_db(*increments) as db:
            await change_functions(db.owner, ("NOW()", fixed))
            refused = []
            for back in range(1, 7):
                label = await db.owner.fetchval(QUARTER_SQL.replace("NOW()", fixed), back)
                with pytest.raises(asyncpg.RaiseError) as e:
                    await db.owner.fetchval("SELECT fn_detach_archived_partition('auth_audit_log', $1)", label)
                refused.append("최근 4분기" in str(e.value))
        assert refused == [True] * 4 + [False] * 2
    asyncio.run(go())


CALLERS = ("public.fn_purge_doc_chunks(varchar)", "public.fn_detach_archived_partition(text,text)",
           "public.fn_purge_pipeline_job_results()")


def _model_bounds() -> dict[str, tuple[int, int, int]]:
    """설정 모델의 칸 → (기본, 최소, 최대)."""
    out = {}
    for name, info in RetentionPolicy.model_fields.items():
        ge = next(m.ge for m in info.metadata if hasattr(m, "ge"))
        le = next(m.le for m in info.metadata if hasattr(m, "le"))
        out[name] = (getattr(DEFAULTS["retention_policy"], name), ge, le)
    return out


def test_settings_model_matches_the_db_function_defaults_and_ranges():
    """설정 모델(APP 저장 · PIPE 읽기)과 DB 정리 함수의 범위 · 기본이 어긋나면 실패."""
    async def go():
        async with isolated_db() as db:
            defs = [await db.owner.fetchval("SELECT pg_get_functiondef($1::regprocedure)", sig) for sig in CALLERS]
        calls = re.findall(r"fn_get_retention_setting\('(\w+)', (\d+), (\d+), (\d+)\)", "\n".join(defs))
        assert len(calls) == 4
        assert {key: tuple(map(int, nums)) for key, *nums in calls} == _model_bounds()

    asyncio.run(go())


def test_policy_api_saves_only_a_full_value_and_the_db_functions_use_it(monkeypatch):
    """네 칸이 다 있어야 저장(빠진 칸을 기본으로 채우지 않음), 정수가 아닌 값 · 범위 밖은 422. 저장한 값을 DB 함수가 바로 읽음."""
    full = {"chunk_keep_versions": 7, "chunk_keep_years": 2, "audit_db_keep_quarters": 6, "job_result_keep_days": 30}

    async def go():
        async with isolated_db() as db:
            owner = db.owner
            await _seed_base(owner)
            for k, v in _base_app_env(db.dsn("rag_app")).items():
                monkeypatch.setenv(k, v)
            app = api_main.create_app(auth_resolver=_resolver())
            async with app.router.lifespan_context(app), http(app) as client:
                admin = {"x-actor": "admin"}
                url = f"{POLICIES_URL}/retention_policy"
                for value, field in (({"chunk_keep_versions": 7}, "value.chunk_keep_years"),
                                     ({**full, "chunk_keep_versions": 7.0}, "value.chunk_keep_versions"),
                                     ({**full, "chunk_keep_years": True}, "value.chunk_keep_years"),
                                     ({**full, "audit_db_keep_quarters": 1}, "value.audit_db_keep_quarters"),
                                     ({**full, "job_result_keep_days": 366}, "value.job_result_keep_days")):
                    r = await client.put(url, headers=admin, json={"version": 0, "value": value, "reason": "보관 기간"})
                    assert (r.status_code, r.json()["error"]["code"], r.json()["error"]["field"]) == (
                        422, "VALIDATION_FAILED", field), r.text
                assert await _policy_audits(owner) == []
                r = await client.put(url, headers=admin, json={"version": 0, "value": full, "reason": "보관 기간 조정"})
                assert r.status_code == 200, r.text
                assert (r.json()["version"], r.json()["sync_details"]) == (1, {"app": "synced", "pipe": None})
                assert app.state.settings_snapshot.retention_policy.chunk_keep_versions == 7
            stored = json.loads(await owner.fetchval(
                "SELECT setting_value::text FROM system_setting WHERE setting_key = 'retention_policy'"))
            assert stored == full
            got = {key: await owner.fetchval("SELECT fn_get_retention_setting($1, $2, $3, $4)", key, *bounds)
                   for key, bounds in _model_bounds().items()}
            assert got == full
            [audit] = await _policy_audits(owner)
            assert audit["actor"] == ADMIN_ID and (audit["before"], audit["after"]) == (
                DEFAULTS["retention_policy"].model_dump(mode="json"), full)

    asyncio.run(go())
