"""분기를 한국 시각으로 옮기는 증분 20261228_01: 줄을 하나도 잃지 않고 제 분기로 옮기고, 표의 나머지는 그대로이며, 어긋나면 모두 되돌림."""
import asyncio
import re
from datetime import datetime, timedelta

import asyncpg
import pytest
from integration_common import INCREMENTS, MIGRATIONS, own_partitions
from quarters_common import OWNER, SEOUL_NAME, UTC_NAME, start_of
from test_api_rate_limits import FIN, HR, isolated_db

from rag_shared.current_version import KST

NAME = "20261228_01_quarter_kst"
SQL = (MIGRATIONS / f"{NAME}.sql").read_text(encoding="utf-8")
UNDO = (MIGRATIONS.parents[1] / "proposals" / "v2.4" / "quarter-kst.rollback.sql").read_text(encoding="utf-8")
BEFORE = tuple(name for name in INCREMENTS if name < NAME and name not in ("20261208_02_document_archive_pin", "20261209_01_review_task_update_grant",
                                                                           "20261209_02_pipeline_job_result_select_grant"))
TABLES = {"auth_audit_log": "created_at", "answer_feedback": "created_at", "doc_lineage_event": "occurred_at"}
Q4 = 2026 * 4 + 3
TICK = timedelta(microseconds=1)
INSERTS = {
    # 사용자와 부서는 떼어 낸 동안에도 외래 키가 봄
    "auth_audit_log": f"INSERT INTO auth_audit_log (action, actor_user_id, detail_json, created_at) VALUES ('doc_view', '{FIN}', jsonb_build_object('n', $2::int), $1)",
    "answer_feedback": "INSERT INTO answer_feedback (user_id, dept_code, resolved_by, query_text, feedback_type, cited_chunk_ids, comment, created_at)"
                       f" VALUES ('{FIN}', 'FIN', '{HR}', '질문', 'like', ARRAY['가', NULL], $2::int::text, $1)",
    "doc_lineage_event": "INSERT INTO doc_lineage_event (doc_lineage_key, stage, outcome, metrics_json, occurred_at)"
                         " VALUES ('k', 's', 'ok', jsonb_build_object('n', $2::int), $1)",
}
BOUNDS = """SELECT c.relname, pg_get_expr(c.relpartbound, c.oid) FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid
WHERE i.inhparent = ANY($1::text[]::regclass[]) ORDER BY 1"""
# 표 · 색인 · 제약 · 트리거 · 칸: 붙인 구간 말고 모두. OID 가 바뀌는 것은 이름으로
SHAPE = {
    "표": "SELECT c.relname, c.oid, c.relowner::regrole::text, c.relacl::text, c.relkind::text, c.relispartition, c.reloptions, c.relreplident::text FROM t JOIN pg_class c USING (oid)",
    "색인": """SELECT i.indexrelid::regclass::text, i.indexrelid, pg_get_indexdef(i.indexrelid), i.indisvalid, i.indisprimary, h.inhparent::regclass::text
              FROM t JOIN pg_index i ON i.indrelid = t.oid LEFT JOIN pg_inherits h ON h.inhrelid = i.indexrelid""",
    "제약": """SELECT c.conrelid::regclass::text, c.conname, c.contype::text, pg_get_constraintdef(c.oid), c.convalidated, c.conislocal, c.coninhcount, p.conname AS parent
              FROM t JOIN pg_constraint c ON c.conrelid = t.oid LEFT JOIN pg_constraint p ON p.oid = c.conparentid""",
    "트리거": """SELECT g.tgrelid::regclass::text, regexp_replace(g.tgname, '[0-9]+$', '') AS name, g.tgenabled::text, g.tgtype, g.tgfoid::regproc::text,
                      g.tgisinternal, g.tgparentid <> 0 AS cloned FROM t JOIN pg_trigger g ON g.tgrelid = t.oid""",
    "칸": """SELECT a.attrelid::regclass::text, a.attname, a.attnum, a.atttypid::regtype::text, a.attnotnull, a.attislocal, a.attinhcount, a.attacl::text,
                   pg_get_expr(d.adbin, d.adrelid) AS initial FROM t JOIN pg_attribute a ON a.attrelid = t.oid
            LEFT JOIN pg_attrdef d ON (d.adrelid, d.adnum) = (a.attrelid, a.attnum) WHERE a.attnum > 0""",
    "함수": """SELECT p.proname, p.oid, p.proowner::regrole::text, p.proacl::text, p.prosecdef, p.proconfig, p.prorettype::regtype::text
              FROM pg_proc p WHERE p.proname ~ '^fn_(ensure|detach)_' AND p.pronamespace = 'public'::regnamespace""",
}
PART = "WITH t AS (SELECT oid FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relkind IN ('r', 'p') AND relname ~ '^(auth_audit_log|answer_feedback|doc_lineage_event)')\n"


async def shape(owner) -> dict:
    return {what: sorted((tuple(row) for row in await owner.fetch(PART + sql)), key=repr) for what, sql in SHAPE.items()}


async def bounds(owner) -> dict[str, tuple[datetime, datetime] | None]:
    found = {}
    for name, text in await owner.fetch(BOUNDS, list(TABLES)):
        ends = re.findall(r"'([^']+)'", text)
        found[name] = tuple([await owner.fetchval("SELECT $1::text::timestamptz", end) for end in ends]) or None
    return found


def expected(zone: str) -> dict:
    regular = {f"{table}_{i // 4}_q{i % 4 + 1}": (start_of(i, zone), start_of(i + 1, zone)) for table in TABLES for i in (Q4, Q4 + 1, Q4 + 2)}
    return dict(sorted((regular | {f"{table}_default": None for table in TABLES}).items()))


async def lines(owner) -> dict[str, list]:
    return {table: [tuple(row) for row in await owner.fetch(f"SELECT t::text, t.{at} FROM {table} t ORDER BY 1")] for table, at in TABLES.items()}


async def places(owner) -> dict[str, dict[datetime, str]]:
    return {table: {row["at"]: row["place"].removeprefix(f"{table}_") for row in await owner.fetch(f"SELECT {at} AS at, tableoid::regclass::text AS place FROM {table}")}
            for table, at in TABLES.items()}


async def fill(owner, times) -> None:
    for table, sql in INSERTS.items():
        await owner.executemany(sql, [(at, n) for n, at in enumerate(times)])


async def apply(conn, sql: str = SQL) -> None:
    """배포 도구처럼 이관 역할 · 좁은 검색 경로로 한 트랜잭션에서."""
    async with conn.transaction():
        await conn.execute(f"SET LOCAL ROLE {OWNER}; SET LOCAL search_path = pg_catalog, pg_temp")
        await conn.execute(sql)


def on_db(work, increments=BEFORE):
    async def go():
        async with isolated_db(increments) as db:
            await own_partitions(db.owner, OWNER)
            await db.owner.execute(f'REVOKE TEMPORARY ON DATABASE "{db.name}" FROM PUBLIC')  # 서버의 이관 역할은 임시 표를 만들지 못함
            await work(db.owner, db)
    asyncio.run(go())


async def told(owner, sql: str = SQL) -> dict[str, int]:
    """넣으며 알린 것: 표 → 들어온 줄."""
    found = {}

    def listen(_, message) -> None:
        if moved := re.fullmatch(r"(\w+): (\d+) rows moved in", message.message):
            found[moved[1]] = int(moved[2])
    owner.add_log_listener(listen)
    await owner.execute("SET client_min_messages = notice")
    try:
        await apply(owner, sql)
        await asyncio.sleep(0)
    finally:
        owner.remove_log_listener(listen)
    return found


def seoul(year, month, day, hour=0):
    return datetime(year, month, day, hour, tzinfo=KST)


# 지금 넣을 때(2026_q4 앞의 줄은 기본 파티션에) · 새해 첫날 아침이 지난 뒤에 넣을 때. 시각 → (앞의 자리, 뒤의 자리)
NOW = {
    seoul(2026, 10, 1) - TICK: ("default", "default"), seoul(2026, 10, 1): ("default", "2026_q4"), seoul(2026, 10, 1, 9) - TICK: ("default", "2026_q4"),
    seoul(2026, 10, 1, 9): ("2026_q4", "2026_q4"), seoul(2026, 12, 27, 14): ("2026_q4", "2026_q4"),
}
LATER = NOW | {
    seoul(2027, 1, 1) - TICK: ("2026_q4", "2026_q4"), seoul(2027, 1, 1): ("2026_q4", "2027_q1"), seoul(2027, 1, 1, 9) - TICK: ("2026_q4", "2027_q1"),
    seoul(2027, 1, 1, 9): ("2027_q1", "2027_q1"), seoul(2027, 4, 1, 3): ("2027_q1", "2027_q2"), seoul(2027, 7, 1) - TICK: ("2027_q2", "2027_q2"),
    seoul(2027, 7, 1, 3): ("2027_q2", "default"), seoul(2027, 8, 1): ("default", "default"),
}


@pytest.mark.parametrize("zone", [UTC_NAME, SEOUL_NAME, "America/New_York"])
@pytest.mark.parametrize("rows", [{}, NOW, LATER], ids=["empty", "now", "after_new_year"])
def test_every_row_is_kept_and_stands_in_its_quarter_of_korean_time(rows, zone):
    async def work(owner, db):
        await owner.execute(f"SET timezone = '{zone}'")
        await fill(owner, rows)
        was, had = await shape(owner), await lines(owner)
        assert all(was.values()) and await bounds(owner) == expected(UTC_NAME)
        assert await places(owner) == {table: {at: place for at, (place, _) in rows.items()} for table in TABLES}
        moved = await told(owner)
        assert moved == {f"{table}_{part}": sum(after == part != before for before, after in rows.values())
                         for table in TABLES for part in ("2026_q4", "2027_q1", "2027_q2", "default")}
        after = {table: {at: place for at, (_, place) in rows.items()} for table in TABLES}
        assert await bounds(owner) == expected(SEOUL_NAME) and await places(owner) == after
        assert await lines(owner) == had and await shape(owner) == was
        at_rest = await owner.fetch("SELECT oid, relfilenode, xmin::text FROM pg_class WHERE relname ~ '^(auth_audit_log|answer_feedback|doc_lineage_event)' ORDER BY 1")
        await apply(owner)  # 두 번째는 표에 손대지 않음
        assert at_rest == await owner.fetch("SELECT oid, relfilenode, xmin::text FROM pg_class WHERE relname ~ '^(auth_audit_log|answer_feedback|doc_lineage_event)' ORDER BY 1")
        await apply(owner, UNDO)
        assert await bounds(owner) == expected(UTC_NAME) and await lines(owner) == had and await shape(owner) == was
        assert await places(owner) == {table: {at: place for at, (place, _) in rows.items()} for table in TABLES}
    on_db(work)


@pytest.mark.parametrize("zone", [UTC_NAME, SEOUL_NAME])
def test_the_functions_add_and_judge_quarters_of_korean_time_in_any_session(zone):
    async def work(owner, db):
        await apply(owner)
        batch = await asyncpg.connect(db.dsn("rag_batch"), server_settings={"timezone": zone})
        try:
            await batch.fetchval("SELECT fn_ensure_next_quarter_partitions()"), await batch.fetchval("SELECT fn_ensure_doc_lineage_partitions()")
            label, lo, hi = await owner.fetchrow("""SELECT to_char(q, 'YYYY"_q"Q'), q AT TIME ZONE 'Asia/Seoul', (q + interval '3 months') AT TIME ZONE 'Asia/Seoul'
                FROM (SELECT date_trunc('quarter', now() AT TIME ZONE 'Asia/Seoul') + interval '6 months' AS q) s""")
            for table in TABLES:
                await owner.execute(f"DROP TABLE {table}_{label}")
            made = await batch.fetchval("SELECT fn_ensure_next_quarter_partitions() || fn_ensure_doc_lineage_partitions()")
            assert set(made) == {f"{table}_{label}" for table in TABLES}
            found = await bounds(owner)
            assert all(found[name] == (lo, hi) for name in made)
            assert await batch.fetchval("SELECT bool_and(has_table_privilege('rag_batch', t, 'SELECT, MAINTAIN')) FROM unnest($1::text[]) t", made)
            assert await batch.fetchval("SELECT cardinality(fn_ensure_next_quarter_partitions() || fn_ensure_doc_lineage_partitions())") == 0
        finally:
            await batch.close()
    on_db(work)


@pytest.mark.parametrize("now, last", [
    ("2027-12-31 23:59:59.999999+09", None), ("2028-01-01 00:00+09", "2026_q4"), ("2028-01-01 08:59+09", "2026_q4"), ("2028-04-01 00:00+09", "2027_q1")])
@pytest.mark.parametrize("zone", [UTC_NAME, SEOUL_NAME])
def test_a_quarter_may_be_detached_from_midnight_in_korea(now, last, zone):
    """마지막 분기까지는 기간이 지났고 그다음부터는 아님. 이력의 함수는 두 분기만 둠."""
    async def work(owner, db):
        await apply(owner)
        for name, args in (("fn_detach_archived_partition", "text, text"), ("fn_detach_doc_lineage_partition", "text")):
            text = await owner.fetchval("SELECT pg_get_functiondef($1::text::regprocedure)", f"public.{name}({args})")
            await owner.execute(text.replace("NOW()", f"'{now}'::timestamptz"))
        await owner.execute(f"SET timezone = '{zone}'")

        async def allowed(call):
            with pytest.raises(asyncpg.RaiseError) as refused:
                await owner.fetchval(call)
            return "검증 증거" in str(refused.value)
        names = [f"{i // 4}_q{i % 4 + 1}" for i in range(Q4 - 1, Q4 + 6)]
        audit = [n for n in names if await allowed(f"SELECT fn_detach_archived_partition('auth_audit_log', '{n}')")]
        assert audit == names[:names.index(last) + 1 if last else 1]
        lineage = [n for n in names if await allowed(f"SELECT fn_detach_doc_lineage_partition('{n}')")]
        assert lineage == names[:len(audit) + 2]
    on_db(work)


def test_a_quarter_detached_before_is_left_alone():
    async def work(owner, db):
        await fill(owner, LATER)
        await owner.execute("ALTER TABLE auth_audit_log DETACH PARTITION auth_audit_log_2026_q4")
        old = await owner.fetch("SELECT * FROM auth_audit_log_2026_q4 ORDER BY 1")
        moved = await told(owner)
        assert moved["auth_audit_log_default"] == 1  # 마지막 분기 뒤의 줄. 2026_q4 의 몫은 처음부터 기본 파티션에 있었음
        assert await owner.fetch("SELECT * FROM auth_audit_log_2026_q4 ORDER BY 1") == old
        assert "auth_audit_log_2026_q4" not in await bounds(owner)
        assert (await places(owner))["auth_audit_log"][seoul(2026, 10, 1)] == "default"
    on_db(work)


async def refused(owner, error, match: str, before=None) -> None:
    was = await shape(owner), await bounds(owner), await lines(owner)
    with pytest.raises(error, match=match):
        await apply(owner)
    assert (await shape(owner), await bounds(owner), await lines(owner)) == was
    assert not await owner.fetchval(INCREMENTS[NAME])


@pytest.mark.parametrize("damage", ["RETURN NULL;", "NEW.detail_json := '{}'; RETURN NEW;"], ids=["lost", "changed"])
def test_a_lost_or_changed_row_undoes_everything(damage):
    async def work(owner, db):
        await fill(owner, LATER)
        await owner.execute(f"CREATE FUNCTION public.damage() RETURNS trigger LANGUAGE plpgsql AS $f$ BEGIN {damage} END $f$;"
                            "CREATE TRIGGER damage BEFORE INSERT ON auth_audit_log_2027_q1 FOR EACH ROW EXECUTE FUNCTION public.damage()")
        await refused(owner, asyncpg.RaiseError, "The rows of auth_audit_log changed")
    on_db(work)


@pytest.mark.parametrize("change, match", [
    ("ALTER TABLE auth_audit_log_2027_q1 OWNER TO postgres", "owned by the migration role"),
    ("ALTER TABLE answer_feedback_2027_q1 RENAME TO answer_feedback_early", "answer_feedback_early are not the quarter"),
    ("ALTER TABLE doc_lineage_event DETACH PARTITION doc_lineage_event_2027_q2;"
     "ALTER TABLE doc_lineage_event ATTACH PARTITION doc_lineage_event_2027_q2 FOR VALUES FROM ('2027-04-01 00:00+00') TO ('2027-06-01 00:00+00')", "2027_q2 are not the quarter"),
    ("ALTER TABLE answer_feedback DETACH PARTITION answer_feedback_default", "has no default partition"),
])
def test_an_unexpected_database_is_refused(change, match):
    async def work(owner, db):
        await owner.execute(change)
        await refused(owner, asyncpg.RaiseError, match)
    on_db(work)


def test_a_table_in_use_stops_the_migration_within_seconds():
    async def work(owner, db):
        await fill(owner, NOW)
        reader = await asyncpg.connect(db.dsn("rag_app"))
        try:
            async with reader.transaction():
                await reader.fetchval("SELECT count(*) FROM auth_audit_log")
                async with asyncio.timeout(15):
                    await refused(owner, asyncpg.LockNotAvailableError, "lock timeout")
        finally:
            await reader.close()
        await apply(owner)
    on_db(work)


@pytest.mark.parametrize("sql", [SQL, UNDO], ids=["apply", "undo"])
def test_with_the_stream_on_the_rows_move_and_do_not_enter_it_again(sql):
    """`activate.sql` 의 발행 그대로. 붙어 있는 표의 줄을 고치면 이 발행이 막지만, 줄은 떼어 낸 동안 옮김."""
    async def work(owner, db):
        if await owner.fetchval("SHOW wal_level") != "logical":
            pytest.skip("wal_level = logical 인 DB 에서만")
        await fill(owner, LATER)
        if sql is UNDO:
            await apply(owner)
        activate = (MIGRATIONS.parents[3] / "apps" / "rag_stream" / "activate.sql").read_text(encoding="utf-8")
        await owner.execute(activate[activate.index("CREATE PUBLICATION"):activate.index("GRANT USAGE")])
        with pytest.raises(asyncpg.PostgresError, match="cannot update table"):
            await owner.execute("UPDATE auth_audit_log SET ip_address = NULL")
        slot = db.name
        await owner.execute(f"SELECT pg_create_logical_replication_slot('{slot}', 'pgoutput')")
        changes = f"""SELECT count(*) FROM pg_logical_slot_get_binary_changes('{slot}', NULL, NULL, 'proto_version', '1', 'publication_names', 'pub_rag_cdc')
            WHERE get_byte(data, 0) IN (ascii('I'), ascii('U'), ascii('D'), ascii('T'))"""
        try:
            await owner.execute(INSERTS["auth_audit_log"], seoul(2027, 1, 1), 1)
            assert await owner.fetchval(changes) == 1  # 흐름이 살아 있음
            was = await places(owner)
            await apply(owner, sql)
            assert await places(owner) != was and await owner.fetchval(changes) == 0
            await owner.execute(INSERTS["auth_audit_log"], seoul(2027, 1, 1), 2)
            assert await owner.fetchval(changes) == 1
        finally:
            await owner.execute(f"SELECT pg_drop_replication_slot('{slot}')")
    on_db(work)


def test_the_undo_file_is_the_increment_with_the_other_time_zone():
    body = lambda text: text[text.index("DO $quarters$"):]  # noqa: E731
    assert body(SQL).replace("'Asia/Seoul'", "'UTC'") == body(UNDO)
