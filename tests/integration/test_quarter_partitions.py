"""분기 이관의 고르기와 견주기를 실제 `rag_batch` 권한으로: 넘었는지가 떼는 함수와 같고, 쓴 파일을 되읽으면 DB 와 같음."""
import asyncio
from datetime import datetime, timedelta

import asyncpg
import pytest
from quarters_common import (SEOUL_NAME, UTC_NAME, add_audit, add_feedback, add_partition, change_functions, index_of, keep_quarters,
                             name_of, rebuild_partitions, set_policy, start_of)
from test_api_rate_limits import isolated_db

from rag_pipeline.jobs import JobConfigError, quarters
from rag_pipeline.jobs.quarters import count_quarter, keep_from, read_quarters, stray_rows, unfinished_feedback, write_quarter
from rag_pipeline.parquet_file import count_content, read_metadata, read_rows
from rag_shared.audit import RETENTION_TABLES
from rag_shared.current_version import KST
from rag_shared.policy_settings.feedback_policy import FeedbackPolicy

Q4 = 2026 * 4 + 3  # 2026 년 4 분기
TIMES = [datetime(2027, 1, 1, 0, tzinfo=KST) - timedelta(microseconds=1), datetime(2027, 1, 1, 0, tzinfo=KST), datetime(2027, 1, 1, 3, tzinfo=KST),
         datetime(2027, 1, 1, 9, tzinfo=KST) - timedelta(microseconds=1), datetime(2027, 1, 1, 9, tzinfo=KST), datetime(2026, 11, 30, 12, tzinfo=KST)]


def on_db(work):
    async def go():
        async with isolated_db() as db:
            batch = await asyncpg.connect(db.dsn("rag_batch"))
            try:
                assert await batch.fetchval("SELECT session_user") == "rag_batch"
                return await work(db.owner, batch)
            finally:
                await batch.close()
    return asyncio.run(go())


async def function_allows(batch, table: str, name: str) -> bool:
    """떼는 함수가 기간은 지났다고 보는지(확인 기록이 없어 그다음에서 멈춤)."""
    with pytest.raises(asyncpg.RaiseError) as refused:
        await batch.fetchval("SELECT fn_detach_archived_partition($1, $2)", table, name)
    assert ("보관 대상" in str(refused.value)) != ("검증 증거" in str(refused.value))
    return "검증 증거" in str(refused.value)


def test_what_is_due_is_what_the_database_function_would_detach(monkeypatch):
    async def work(owner, batch):
        await rebuild_partitions(owner, Q4 - 8, Q4 + 2)
        rule, shown, seen = quarters.KEEP_FROM_SQL, "NOW()", set()
        for now in TIMES:
            fixed = f"'{now.isoformat()}'::timestamptz"
            await change_functions(owner, (shown, fixed))
            monkeypatch.setattr(quarters, "KEEP_FROM_SQL", rule.replace("NOW()", fixed))
            shown = fixed
            for zone in (UTC_NAME, SEOUL_NAME):  # 접속의 시간대는 상관없음
                await batch.execute(f"SET timezone = '{zone}'")
                for keep in (2, 4, 7):
                    await keep_quarters(owner, keep)
                    before = await keep_from(batch, keep)
                    for table in RETENTION_TABLES:
                        attached = await read_quarters(batch, table)
                        due = [q.name for q in attached if q.lo < before]
                        assert due == [q.name for q in attached if await function_allows(batch, table, q.name)], (now, keep)
                        seen.add((keep, now >= TIMES[1], len(due)))
        assert {found for found in seen if found[0] == 4} == {(4, False, 4), (4, True, 5)}  # 한국 자정에 분기가 바뀜
    on_db(work)


@pytest.mark.parametrize("name, lo, hi", [
    ("2020_q1", start_of(2020 * 4 + 1), start_of(2020 * 4 + 2)),  # 이름은 1 분기, 구간은 2 분기
    ("2020_q1", start_of(2020 * 4), start_of(2020 * 4 + 2)),  # 두 분기
    ("2020_q1", start_of(2020 * 4), start_of(2020 * 4 + 1) - timedelta(days=1)),
    ("2020_q1", start_of(2020 * 4) + timedelta(days=1), start_of(2020 * 4 + 1)),
    ("2020", start_of(2020 * 4), start_of(2020 * 4 + 1)),
    ("2020_q1", start_of(2020 * 4, UTC_NAME), start_of(2020 * 4 + 1, UTC_NAME)),  # 증분 20261228_01 을 넣기 전
])
def test_a_partition_whose_name_is_not_its_quarter_stops_the_work(name, lo, hi):
    async def work(owner, batch):
        await add_partition(owner, "auth_audit_log", name, lo, hi)
        with pytest.raises(JobConfigError, match="20261228_01"):
            await read_quarters(batch, "auth_audit_log")
    on_db(work)


def test_the_file_holds_every_row_and_column_and_a_later_change_is_noticed(tmp_path):
    async def work(owner, batch):
        await rebuild_partitions(owner, Q4 - 6, Q4)
        old = Q4 - 6
        await add_audit(owner, start_of(old), 25)
        await add_audit(owner, start_of(old + 1) - timedelta(seconds=1))  # 분기의 마지막 1초
        await add_audit(owner, start_of(old + 1))
        await add_feedback(owner, start_of(old))
        await add_feedback(owner, start_of(old), "like", "open")
        for table, rows in (("auth_audit_log", 26), ("answer_feedback", 2)):
            found = (await read_quarters(batch, table))[0]
            path = tmp_path / table
            written = await write_quarter(batch, found, path)
            async with batch.transaction():
                counted = await count_quarter(batch, found)
            assert written == counted == count_content(path) and written.rows == rows
            columns = [r["attname"] for r in await owner.fetch(
                "SELECT attname FROM pg_attribute WHERE attrelid = $1::regclass AND attnum > 0 AND NOT attisdropped ORDER BY attnum", f"public.{table}")]
            lines = [row for part in read_rows(path) for row in part]
            assert list(lines[0]) == columns and [r["created_at"] for r in lines] == sorted(r["created_at"] for r in lines)
            meta = read_metadata(path)
            assert (meta["table"], meta["quarter"], meta["rows"]) == (table, name_of(old), str(rows))
            assert (meta["from"], meta["to"]) == ("2025-04-01T00:00:00+09:00", "2025-07-01T00:00:00+09:00")
        assert lines[0]["cited_chunk_ids"] == ["조각 1", None, ""] and lines[0]["answer_snapshot"] is None
        await owner.execute("UPDATE answer_feedback SET resolution_note = '나중에 고침' WHERE feedback_type <> 'like'")
        async with batch.transaction():
            assert (await count_quarter(batch, found)).sha256 != written.sha256
    on_db(work)


def test_a_column_of_an_unknown_type_is_not_left_out_quietly(tmp_path):
    async def work(owner, batch):
        await owner.execute("ALTER TABLE auth_audit_log ADD COLUMN amount numeric")
        found = (await read_quarters(batch, "auth_audit_log"))[0]
        with pytest.raises(JobConfigError, match="amount"):
            await write_quarter(batch, found, tmp_path / "a")
        assert not (tmp_path / "a").exists()
    on_db(work)


def test_only_feedback_someone_can_still_handle_holds_a_quarter_back():
    async def work(owner, batch):
        await rebuild_partitions(owner, Q4 - 6, Q4)
        at = start_of(Q4 - 6)
        found = (await read_quarters(batch, "answer_feedback"))[0]
        usual = FeedbackPolicy()
        for kind, status in (("like", "open"), ("error_report", "resolved"), ("revision_request", "dismissed")):
            await add_feedback(owner, at, kind, status)
        assert await unfinished_feedback(batch, found, usual) == 0
        await add_feedback(owner, at, "error_report", "in_review")
        assert await unfinished_feedback(batch, found, usual) == 1
        # 검토 중에서 더 가지 않게 정한 회사에서는 그것이 끝난 상태
        company = FeedbackPolicy(transitions={"open": ("in_review",)}, final_states=("in_review",))
        assert await unfinished_feedback(batch, found, company) == 0
        reopens = FeedbackPolicy(transitions={"open": ("resolved",), "in_review": ("resolved",), "resolved": ("in_review",)}, final_states=("dismissed",))
        assert not reopens.ended("resolved") and not reopens.unhandled("resolved")
        assert await unfinished_feedback(batch, found, reopens) == 1  # 다시 열 수 있어도 처리한 것은 옮김. 검토 중인 하나만
        await set_policy(owner, "feedback_policy", company.model_dump(mode="json"))  # DB 도 받는 설정
        await add_feedback(owner, at, "error_report", "open")
        assert await unfinished_feedback(batch, found, company) == 1
    on_db(work)


def test_old_rows_in_the_default_partition_are_counted():
    async def work(owner, batch):
        await rebuild_partitions(owner, Q4 - 4, Q4)
        before = start_of(Q4 - 4)
        assert await stray_rows(batch, "auth_audit_log", before) == 0
        await add_audit(owner, before - timedelta(days=1), 3)
        assert await stray_rows(batch, "auth_audit_log", before) == 3
        assert index_of(before) == Q4 - 4
    on_db(work)
