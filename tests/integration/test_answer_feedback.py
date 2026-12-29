"""피드백이 답변을 가리킬 때(계획 4.2): 본인 것만 이어지고, 저장보다 먼저 와도 이어지고, 기다리던 줄은 두 줄로 옮겨지고, 어떻게 실패해도
신고는 남음. 앱은 실제 `rag_app` 권한."""
import asyncio
import json
import time
import uuid

import asyncpg
import pytest
import test_answer_record as record
from integration_accounts import LOGIN
from integration_common import MIGRATIONS, apply_increment
from requester import headers
from test_answer_record import app_account, ask, counts, rows, set_mode  # noqa: F401
from test_api_search import _requester  # noqa: F401  (autouse 고정물)

from rag_api.audit import later
from rag_api.audit.later import drain
from rag_api.qa import trail_store


async def report(client, trace_id, who="fin", **body):
    response = await client.post("/api/v1/feedback", headers=headers(LOGIN[who]),
                                 json={"feedback_type": "error_report", "question": "출장비 정산 기준", "answer_trace_id": trace_id, **body})
    assert response.status_code == 201, response.text
    return response.json()["feedback_id"]


def failures(caplog, lost=()):
    """잇기 실패. 못 썼다는 알림(`audit.write_failed`)은 `lost`, 곧 다시 옮기기까지 실패한 때에만 나야 함."""
    assert record.failures(caplog) == list(lost)
    return record.failures(caplog, "feedback.link_failed")


async def waiting(conn) -> int:
    """저장을 기다리는 신고."""
    return await conn.fetchval("SELECT count(*) FROM answer_pending_feedback")


def hold_the_save(monkeypatch) -> asyncio.Event:
    """답변의 저장을 시작하기 바로 앞에서 멈춤. 풀 때까지 응답과 신고는 그대로 됨."""
    go_on, save = asyncio.Event(), trail_store._save

    async def later_save(*args):
        await go_on.wait()
        await save(*args)
    monkeypatch.setattr(trail_store, "_save", later_save)
    return go_on


async def linked(conn, feedback_id):
    return await conn.fetchval("SELECT trace_id FROM answer_feedback WHERE feedback_id = $1::text::uuid", feedback_id)


@pytest.mark.parametrize("mode", ["all", "feedback_only"])
def test_feedback_is_linked_to_the_answer_of_the_same_person(app_account, caplog, mode):
    async def run(client, conn):
        await set_mode(client, conn, mode)
        first, other = (await ask(client))["trace_id"], (await ask(client))["trace_id"]
        await drain()
        assert await linked(conn, await report(client, first, who="hr")) is None  # 남의 번호: 신고는 받고 잇지 않음
        assert await linked(conn, await report(client, f"qa-{uuid.uuid4().hex}")) is None  # 없는 번호
        waiting = await conn.fetchrow("SELECT * FROM answer_pending WHERE trace_id = $1", first)
        assert await linked(conn, await report(client, first, feedback_type="like")) == first
        audit, run_row = await rows(conn, first)
        assert audit["ip_address"] == "127.0.0.1" and json.loads(run_row["r"])["evidence"]
        if mode == "feedback_only":  # 옮긴 것은 답할 때의 값 그대로, 답한 시각도 그대로
            assert (json.loads(audit["d"]), json.loads(run_row["r"]), run_row["answered_at"]) == (
                json.loads(waiting["event"]), json.loads(waiting["run"]), waiting["answered_at"])
        assert await linked(conn, await report(client, first)) == first  # 같은 답에 두 번째 피드백
        assert await counts(conn) == ({"audit": 2, "run": 2, "pending": 0} if mode == "all" else {"audit": 1, "run": 1, "pending": 1})
        assert (await rows(conn, other))[0] is None or mode == "all"  # 피드백이 온 것만
        assert failures(caplog) == []
    app_account(run)


@pytest.mark.parametrize("mode", ["all", "feedback_only"])
@pytest.mark.parametrize("before, along", [(1, 0), (4, 0), (2, 3), (0, 4)])
def test_reports_that_come_before_the_save_are_linked_when_it_is_done(app_account, caplog, monkeypatch, mode, before, along):
    """`before` 는 저장 앞에 끝난 신고, `along` 은 저장과 함께 도는 신고: 어느 차례든 모두 이어지고 기록은 하나."""
    async def run(client, conn):
        await set_mode(client, conn, mode)
        go_on = hold_the_save(monkeypatch)
        trace_id = (await ask(client))["trace_id"]
        ids = await asyncio.gather(*(report(client, trace_id) for _ in range(before)))
        assert [await linked(conn, i) for i in ids] == [None] * before
        go_on.set()
        ids += await asyncio.gather(*(report(client, trace_id) for _ in range(along)))
        await drain()
        assert [await linked(conn, i) for i in ids] == [trace_id] * (before + along)
        assert await counts(conn) == {"audit": 1, "run": 1, "pending": 0} and await waiting(conn) == 0
        assert failures(caplog) == []
    app_account(run)


@pytest.mark.parametrize("mode, left", [("all", {"audit": 1, "run": 1, "pending": 0}), ("feedback_only", {"audit": 0, "run": 0, "pending": 1})])
def test_a_report_of_another_person_before_the_save_is_not_linked(app_account, monkeypatch, mode, left):
    async def run(client, conn):
        await set_mode(client, conn, mode)
        go_on = hold_the_save(monkeypatch)
        trace_id = (await ask(client))["trace_id"]
        other = await report(client, trace_id, who="hr")
        go_on.set()
        assert await counts(conn) == left and await linked(conn, other) is None  # 남의 신고로는 임시 줄도 옮겨지지 않음
        assert await waiting(conn) == 1  # 기한이 지나면 정리가 지움
        assert await linked(conn, await report(client, trace_id)) == trace_id
    app_account(run)


@pytest.mark.parametrize("answered, reported, want", [("all", "off", False), ("feedback_only", "off", False), ("off", "all", False),
                                                      ("feedback_only", "all", True), ("all", "feedback_only", True)])
def test_the_setting_changed_between_the_answer_and_the_report(app_account, monkeypatch, answered, reported, want):
    async def run(client, conn):
        go_on = hold_the_save(monkeypatch)
        await set_mode(client, conn, answered)
        trace_id = (await ask(client))["trace_id"]
        await set_mode(client, conn, reported)
        feedback_id = await report(client, trace_id)
        assert await waiting(conn) == (reported != "off")  # 끈 회사에서는 기다리는 줄도 남기지 않음
        go_on.set()
        await drain()
        assert (await linked(conn, feedback_id) == trace_id) is want
    app_account(run)


@pytest.mark.parametrize("mode", ["all", "feedback_only"])
def test_a_report_during_a_slow_save_is_linked_after_it(app_account, caplog, test_dsn, monkeypatch, mode):
    """저장이 번호의 잠금을 쥔 채 신고의 상한보다 오래 걸림: 신고는 먼저 끝나고, 다시 하기가 이음."""
    monkeypatch.setattr(trail_store, "LINK_LIMIT_S", 0.3)

    async def run(client, conn):
        await set_mode(client, conn, mode)
        holder = await asyncpg.connect(test_dsn)
        async with holder.transaction():
            await holder.execute("LOCK TABLE answer_run, answer_pending IN ACCESS EXCLUSIVE MODE")
            trace_id = (await ask(client))["trace_id"]
            async with asyncio.timeout(5):  # 저장이 표를 기다릴 때까지
                while not await conn.fetchval("SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' AND query LIKE 'INSERT INTO answer_%'"):
                    await asyncio.sleep(0.02)
            started = time.monotonic()
            feedback_id = await asyncio.wait_for(report(client, trace_id), 5)
            assert time.monotonic() - started < 1.5
        await holder.close()
        assert await counts(conn) == {"audit": 1, "run": 1, "pending": 0} and failures(caplog) == ["TimeoutError"]
        assert await linked(conn, feedback_id) == trace_id and await waiting(conn) == 0
    app_account(run)


async def blocked(conn) -> int:
    """잠금을 기다리는 연결."""
    return await conn.fetchval("SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' AND datname = current_database()")


async def until(ready) -> None:
    async with asyncio.timeout(5):
        while not await ready():
            await asyncio.sleep(0.02)


def test_a_save_keeps_its_audit_while_a_report_holds_the_number(app_account, caplog, test_dsn, monkeypatch):
    """신고가 번호의 잠금을 쥔 채 신고 표를 저장의 상한보다 오래 기다림: `all` 의 두 줄은 먼저 들어가고, 신고는 다시 하기가 이음."""
    monkeypatch.setattr(trail_store, "LINK_LIMIT_S", 0.2)
    monkeypatch.setattr(later, "WRITE_LIMIT_S", 1.0)

    async def run(client, conn):
        go_on = hold_the_save(monkeypatch)
        trace_id = (await ask(client))["trace_id"]
        holder = await asyncpg.connect(test_dsn)
        async with holder.transaction():
            await holder.execute("LOCK TABLE answer_feedback IN ACCESS EXCLUSIVE MODE")
            sent = asyncio.create_task(report(client, trace_id))
            await until(lambda: blocked(conn))
            go_on.set()
            assert await counts(conn) == {"audit": 1, "run": 1, "pending": 0}  # 표가 아직 잠긴 때
        await holder.close()
        feedback_id = await sent
        await drain()
        assert failures(caplog) == ["TimeoutError"] * 2  # 저장의 잇기와 신고의 줄 남기기
        assert await linked(conn, feedback_id) == trace_id and await waiting(conn) == 0
    app_account(run)


def test_a_waiting_row_is_kept_while_the_audit_table_is_locked(app_account, caplog, test_dsn, monkeypatch):
    """`feedback_only` 의 임시 줄은 감사 표에 쓰지 않으므로, 감사 표가 저장의 상한보다 오래 막혀도 남음."""
    monkeypatch.setattr(trail_store, "LINK_LIMIT_S", 0.5)
    monkeypatch.setattr(later, "WRITE_LIMIT_S", 1.0)

    async def run(client, conn):
        await set_mode(client, conn, "feedback_only")
        holder = await asyncpg.connect(test_dsn)
        async with holder.transaction():
            await holder.execute("LOCK TABLE auth_audit_log IN ACCESS EXCLUSIVE MODE")
            await ask(client)
            await until(lambda: blocked(conn))
            await drain()  # 표가 아직 잠긴 때
        await holder.close()
        assert failures(caplog) == ["TimeoutError"]
        assert await counts(conn) == {"audit": 0, "run": 0, "pending": 1}
    app_account(run)


@pytest.mark.parametrize("long", [False, True])
@pytest.mark.parametrize("in_flight", [True, False])
def test_feedback_only_keeps_the_answer_while_the_reports_are_locked(app_account, caplog, test_dsn, monkeypatch, in_flight, long):
    """신고가 번호를 쥔 채 신고 표를 기다리는 중(`in_flight`)이거나 줄을 남기고 끝난 뒤에 신고 표가 잠김. `long` 은 저장이 잇기를 그만둘
    때까지, 아니면 신고의 상한보다만 오래: 저장은 신고보다 오래 기다려 이음."""
    monkeypatch.setattr(trail_store, "LINK_LIMIT_S", 0.5)
    monkeypatch.setattr(later, "WRITE_LIMIT_S", 2.0)

    async def run(client, conn):
        await set_mode(client, conn, "feedback_only")
        go_on = hold_the_save(monkeypatch)
        trace_id = (await ask(client))["trace_id"]
        feedback_id = None if in_flight else await report(client, trace_id)
        holder = await asyncpg.connect(test_dsn)
        async with holder.transaction():
            await holder.execute("LOCK TABLE answer_feedback IN ACCESS EXCLUSIVE MODE")
            if in_flight:
                sent = asyncio.create_task(report(client, trace_id))
                await until(lambda: blocked(conn))
            go_on.set()

            async def save_is_in():
                return await blocked(conn) > in_flight
            await until(save_is_in)
            await (drain() if long else asyncio.sleep(trail_store.LINK_LIMIT_S))
        await holder.close()
        feedback_id = feedback_id or await sent
        await drain()
        assert failures(caplog) == ["TimeoutError"] * (in_flight + long)  # 신고의 줄 남기기와 저장의 잇기
        kept = long and not in_flight  # 다시 하기가 없는 신고: 임시 줄로 남아 다음 신고가 옮김
        assert await counts(conn) == ({"audit": 0, "run": 0, "pending": 1} if kept else {"audit": 1, "run": 1, "pending": 0})
        assert await linked(conn, feedback_id) == (None if kept else trace_id) and await waiting(conn) == kept
    app_account(run)


@pytest.mark.parametrize("mode", ["all", "feedback_only"])
def test_a_new_quarter_does_not_deadlock_with_a_save_and_a_report(app_account, caplog, test_dsn, monkeypatch, mode):
    """`fn_ensure_next_quarter_partitions` 는 감사 표 → 신고 표 차례로 잠금. 저장이 잠금을 쥔 도중에 그 작업과 둘째 신고가 와도 모두 됨."""
    monkeypatch.setattr(trail_store, "LINK_LIMIT_S", 0.5)  # DB 가 물린 대기를 1초 뒤에 풀어 주기 전에 드러나게
    at, finish, write = asyncio.Event(), asyncio.Event(), trail_store._write_both

    async def slow_write(conn, kept):
        if mode == "all":  # 두 줄을 쓰고 잇기 전
            await write(conn, kept)
        at.set()
        await finish.wait()
        if mode == "feedback_only":  # 잇고 두 줄을 쓰기 전
            await write(conn, kept)

    async def run(client, conn):
        await set_mode(client, conn, mode)
        go_on = hold_the_save(monkeypatch)
        monkeypatch.setattr(trail_store, "_write_both", slow_write)
        trace_id = (await ask(client))["trace_id"]
        first = await report(client, trace_id)
        go_on.set()
        await asyncio.wait_for(at.wait(), 5)
        job, made = await asyncpg.connect(test_dsn), asyncio.Event()

        async def new_quarter():
            work = job.transaction()
            await work.start()
            try:
                for table in ("auth_audit_log", "answer_feedback"):
                    await job.execute(f"CREATE TABLE {table}_far PARTITION OF {table} FOR VALUES FROM ('2099-01-01+00') TO ('2099-04-01+00')")
                    made.set()
            finally:
                await work.rollback()
        making = asyncio.create_task(new_quarter())

        async def job_is_in():
            return made.is_set() or await blocked(conn)
        await until(job_is_in)
        before = await blocked(conn)
        second = asyncio.create_task(report(client, trace_id))

        async def report_is_in():
            return await blocked(conn) > before
        await until(report_is_in)
        finish.set()
        done = await asyncio.gather(making, second, return_exceptions=True)
        await job.close()
        await drain()
        assert done[0] is None and failures(caplog) == []
        assert await counts(conn) == {"audit": 1, "run": 1, "pending": 0} and await waiting(conn) == 0
        assert [await linked(conn, i) for i in (first, done[1])] == [trace_id] * 2
    app_account(run)


@pytest.mark.parametrize("how, code", [("locked", "TimeoutError"), ("refused", "InsufficientPrivilegeError")])
def test_the_report_stays_when_the_waiting_row_cannot_be_written(app_account, caplog, test_dsn, monkeypatch, how, code):
    monkeypatch.setattr(trail_store, "LINK_LIMIT_S", 0.3)

    async def run(client, conn):
        go_on = hold_the_save(monkeypatch)
        trace_id = (await ask(client))["trace_id"]
        holder = await asyncpg.connect(test_dsn)
        try:
            async with holder.transaction():
                if how == "locked":
                    await holder.execute("LOCK TABLE answer_pending_feedback IN ACCESS EXCLUSIVE MODE")
                else:
                    await conn.execute("REVOKE INSERT ON answer_pending_feedback FROM rag_app")
                started = time.monotonic()
                feedback_id = await asyncio.wait_for(report(client, trace_id, comment="금액이 틀려요"), 5)
                assert time.monotonic() - started < 1.5
                assert await conn.fetchval("SELECT comment FROM answer_feedback WHERE feedback_id = $1::text::uuid", feedback_id) == "금액이 틀려요"
                if how == "refused":  # 응답 뒤에 다시 하기도 실패할 때까지
                    async with asyncio.timeout(5):
                        while len(record.failures(caplog, "feedback.link_failed")) < 2:
                            await asyncio.sleep(0.02)
        finally:
            await holder.close()
            await conn.execute("GRANT INSERT ON answer_pending_feedback TO rag_app")
        go_on.set()
        assert await counts(conn) == {"audit": 1, "run": 1, "pending": 0}
        # `all` 이라 감사 줄은 저장이 따로 씀: 다시 하기까지 실패해도 기록을 잃었다고 알리지 않음
        assert failures(caplog) == [code] * (1 if how == "locked" else 2)
        assert await linked(conn, feedback_id) == (trace_id if how == "locked" else None)
    app_account(run)


def test_an_answer_keeps_its_audit_when_linking_fails(app_account, caplog):
    async def run(client, conn):
        await conn.execute("REVOKE EXECUTE ON FUNCTION fn_link_pending_feedback(text, uuid) FROM rag_app")
        try:
            await ask(client)
            assert await counts(conn) == {"audit": 1, "run": 1, "pending": 0} and failures(caplog) == ["InsufficientPrivilegeError"]
        finally:
            await conn.execute("GRANT EXECUTE ON FUNCTION fn_link_pending_feedback(text, uuid) TO rag_app")
    app_account(run)


@pytest.mark.parametrize("bad", ["qa-1", "QA-" + "0" * 32, "qa-" + "0" * 31, "qa-" + "g" * 32, "x" * 500, 1, "", "' OR 1=1"])
def test_a_wrong_shape_is_refused(app_account, bad):
    async def run(client, conn):
        response = await client.post("/api/v1/feedback", headers=headers(LOGIN["fin"]),
                                     json={"feedback_type": "like", "question": "x", "answer_trace_id": bad})
        assert response.status_code == 422 and await conn.fetchval("SELECT count(*) FROM answer_feedback") == 0
    app_account(run)


def test_feedback_without_the_number_or_with_recording_off_is_not_linked(app_account):
    async def run(client, conn):
        await set_mode(client, conn, "feedback_only")
        trace_id = (await ask(client))["trace_id"]
        await drain()
        assert await linked(conn, await report(client, None)) is None
        await set_mode(client, conn, "off")
        assert await linked(conn, await report(client, trace_id)) is None
        assert await counts(conn) == {"audit": 0, "run": 0, "pending": 1}  # 옮기지 않음. 다음 정리가 지움
    app_account(run)


def test_rows_that_waited_are_moved_after_the_company_switched_to_all(app_account):
    async def run(client, conn):
        await set_mode(client, conn, "feedback_only")
        trace_id = (await ask(client))["trace_id"]
        await drain()
        await set_mode(client, conn, "all")
        assert await linked(conn, await report(client, trace_id)) == trace_id
        assert await counts(conn) == {"audit": 1, "run": 1, "pending": 0}
    app_account(run)


def test_an_answer_older_than_the_waiting_time_is_not_taken_even_before_the_nightly_job(app_account):
    async def run(client, conn):
        await set_mode(client, conn, "feedback_only", pending_hours=2)
        old, fresh = (await ask(client))["trace_id"], (await ask(client))["trace_id"]
        await drain()
        await conn.execute("UPDATE answer_pending SET answered_at = now() - CASE trace_id WHEN $1 THEN interval '121 minutes' ELSE interval '119 minutes' END", old)
        assert await linked(conn, await report(client, old)) is None
        assert await linked(conn, await report(client, fresh)) == fresh
        assert await conn.fetchval("SELECT string_agg(trace_id, ',') FROM answer_pending") == old  # 03:00 정리까지는 남아 있음
    app_account(run)


def test_two_reports_at_once_move_the_row_once(app_account, caplog):
    async def run(client, conn):
        await set_mode(client, conn, "feedback_only")
        for _ in range(5):
            trace_id = (await ask(client))["trace_id"]
            await drain()
            ids = await asyncio.gather(*(report(client, trace_id) for _ in range(4)))
            assert [await linked(conn, i) for i in ids] == [trace_id] * 4
        assert await counts(conn) == {"audit": 5, "run": 5, "pending": 0} and failures(caplog) == []
    app_account(run)


BREAK = {
    "audit_refused": ("REVOKE INSERT (action) ON auth_audit_log FROM rag_app", "GRANT INSERT (action) ON auth_audit_log TO rag_app", "InsufficientPrivilegeError"),
    "run_refused": ("ALTER TABLE answer_run ADD CONSTRAINT stop CHECK (false) NOT VALID", "ALTER TABLE answer_run DROP CONSTRAINT stop", "CheckViolationError"),
    "same_run_already_there": ("INSERT INTO answer_run SELECT trace_id, answered_at, run FROM answer_pending", "TRUNCATE answer_run", "UniqueViolationError"),
    "no_function": ("ALTER FUNCTION fn_take_answer_pending(text, uuid) RENAME TO gone", "ALTER FUNCTION gone(text, uuid) RENAME TO fn_take_answer_pending",
                    "UndefinedFunctionError"),
}


@pytest.mark.parametrize("why", BREAK)
def test_the_report_stays_when_moving_fails(app_account, caplog, why):
    broken, repaired, code = BREAK[why]

    async def run(client, conn):
        await set_mode(client, conn, "feedback_only")
        trace_id = (await ask(client))["trace_id"]
        await drain()
        await conn.execute(broken)
        try:
            feedback_id = await report(client, trace_id, comment="금액이 틀려요")
            await drain()  # 응답 뒤에 다시 옮기기도 같은 까닭으로 실패
        finally:
            await conn.execute(repaired)
        stored = await conn.fetchrow("SELECT comment, trace_id FROM answer_feedback WHERE feedback_id = $1::text::uuid", feedback_id)
        assert tuple(stored) == ("금액이 틀려요", None) and failures(caplog, lost=[code]) == [code]
        uid = await conn.fetchval("SELECT user_id::text FROM user_account WHERE login_id = $1", LOGIN["fin"])
        assert uid not in caplog.text and "금액이 틀려요" not in caplog.text
        assert await counts(conn) == {"audit": 0, "run": 0, "pending": 1}  # 임시 줄도 그대로라 다음 피드백에 다시 해 봄
        assert await linked(conn, await report(client, trace_id)) == trace_id
    app_account(run)


@pytest.mark.parametrize("blocker", ["SELECT FROM answer_pending FOR UPDATE", "LOCK TABLE answer_run IN ACCESS EXCLUSIVE MODE"])
def test_the_report_does_not_wait_long_for_a_locked_record(app_account, caplog, test_dsn, monkeypatch, blocker):
    monkeypatch.setattr(trail_store, "LINK_LIMIT_S", 0.3)

    async def run(client, conn):
        await set_mode(client, conn, "feedback_only")
        trace_id = (await ask(client))["trace_id"]
        await drain()
        holder = await asyncpg.connect(test_dsn)
        try:
            async with holder.transaction():
                await holder.execute(blocker)
                started = time.monotonic()
                feedback_id = await asyncio.wait_for(report(client, trace_id), 5)  # 상한이 없어지면 멈추지 말고 실패
                assert time.monotonic() - started < 1.5
                assert await linked(conn, feedback_id) is None and failures(caplog) == ["TimeoutError"]
        finally:
            await holder.close()
        assert await counts(conn) == {"audit": 1, "run": 1, "pending": 0} and failures(caplog) == ["TimeoutError"]  # 응답 뒤에 옮겨짐
        assert await linked(conn, feedback_id) == trace_id and await waiting(conn) == 0
        uid = await conn.fetchval("SELECT user_id FROM user_account WHERE login_id = $1", LOGIN["fin"])
        audit, _ = await rows(conn, trace_id)
        assert (audit["actor_user_id"], audit["ip_address"]) == (uid, "127.0.0.1")
        assert await linked(conn, await report(client, trace_id)) == trace_id
        assert await counts(conn) == {"audit": 1, "run": 1, "pending": 0}
    app_account(run)


def test_a_record_that_cannot_be_moved_even_after_the_response_is_reported(app_account, caplog, test_dsn, monkeypatch):
    monkeypatch.setattr(trail_store, "LINK_LIMIT_S", 0.2)
    monkeypatch.setattr(later, "WRITE_LIMIT_S", 0.3)

    async def run(client, conn):
        await set_mode(client, conn, "feedback_only")
        trace_id = (await ask(client))["trace_id"]
        await drain()
        holder = await asyncpg.connect(test_dsn)
        async with holder.transaction():
            await holder.execute("LOCK TABLE answer_run IN ACCESS EXCLUSIVE MODE")
            await asyncio.wait_for(report(client, trace_id), 5)
            await asyncio.wait_for(drain(), 5)
        await holder.close()
        assert await counts(conn) == {"audit": 0, "run": 0, "pending": 1}  # 임시 줄은 그대로라 다음 피드백에 옮겨짐
        assert failures(caplog, lost=["TimeoutError"]) == ["TimeoutError"]
    app_account(run)


def test_moving_again_and_a_second_report_move_the_row_once(app_account, caplog, test_dsn, monkeypatch):
    monkeypatch.setattr(trail_store, "LINK_LIMIT_S", 0.3)

    async def run(client, conn):
        await set_mode(client, conn, "feedback_only")
        trace_id = (await ask(client))["trace_id"]
        await drain()
        holder = await asyncpg.connect(test_dsn)
        async with holder.transaction():
            await holder.execute("SELECT FROM answer_pending FOR UPDATE")
            first = await asyncio.wait_for(report(client, trace_id), 5)
            monkeypatch.setattr(trail_store, "LINK_LIMIT_S", 5)
            second = asyncio.create_task(report(client, trace_id))
            async with asyncio.timeout(5):  # 한쪽은 그 줄을, 다른 쪽은 번호의 잠금을 기다릴 때까지
                while await conn.fetchval("SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' AND query ~ 'fn_take_answer_pending|pg_advisory_xact_lock'") < 2:
                    await asyncio.sleep(0.02)
        await holder.close()
        assert await linked(conn, await second) == trace_id
        assert await counts(conn) == {"audit": 1, "run": 1, "pending": 0} and failures(caplog) == ["TimeoutError"]
        assert await linked(conn, first) == trace_id and await waiting(conn) == 0
    app_account(run)


def test_a_report_that_was_rolled_back_does_not_move_the_row(app_account, caplog, monkeypatch):
    monkeypatch.setattr("rag_api.feedback.service.INSERT_SQL", "SELECT 1 / 0, $1, $2, $3, $4, $5, $6, $7, $8, $9")

    async def fails(*args):
        raise RuntimeError

    async def run(client, conn):
        await set_mode(client, conn, "feedback_only")
        trace_id = (await ask(client))["trace_id"]
        await drain()
        with monkeypatch.context() as broken:
            broken.setattr(trail_store, "got_answer", fails)
            broken.setattr(trail_store, "_move", fails)
            response = await client.post("/api/v1/feedback", headers=headers(LOGIN["fin"]),
                                         json={"feedback_type": "like", "question": "x", "answer_trace_id": trace_id})
        assert response.status_code == 500
        assert await counts(conn) == {"audit": 0, "run": 0, "pending": 1} and failures(caplog) == ["RuntimeError"]
    app_account(run)


def test_a_failed_link_to_a_recorded_answer_is_not_reported_as_a_lost_audit(app_account, caplog, test_dsn, monkeypatch):
    monkeypatch.setattr(trail_store, "LINK_LIMIT_S", 0.3)

    async def run(client, conn):
        trace_id = (await ask(client))["trace_id"]
        await drain()
        holder = await asyncpg.connect(test_dsn)
        async with holder.transaction():
            await holder.execute("LOCK TABLE answer_pending IN ACCESS EXCLUSIVE MODE")
            feedback_id = await asyncio.wait_for(report(client, trace_id), 5)
            assert await linked(conn, feedback_id) is None
        await holder.close()
        assert await counts(conn) == {"audit": 1, "run": 1, "pending": 0} and failures(caplog) == ["TimeoutError"]
        assert await linked(conn, feedback_id) == trace_id  # 응답 뒤에 이어짐
    app_account(run)


def test_reports_are_taken_by_a_database_without_the_increment(app_account, caplog):
    """8.1 을 계획의 순서로 넣을 때(APP 이 먼저, 설정 off)와 뺀 뒤: 신고 접수와 상세가 됨."""
    rollback = (MIGRATIONS.parents[1] / "proposals/v2.4/answer-record.rollback.sql").read_text(encoding="utf-8")
    forward = (MIGRATIONS / "20261226_04_answer_record.sql").read_text(encoding="utf-8")

    async def run(client, conn):
        await conn.execute(f"BEGIN; SET LOCAL ROLE rag_db_migrator; {rollback} ALTER TABLE public.answer_feedback DROP COLUMN trace_id; COMMIT")
        try:
            await set_mode(client, conn, "off")
            ids = [await report(client, f"qa-{uuid.uuid4().hex}")]
            assert failures(caplog) == []
            await set_mode(client, conn, "all")  # 끄지 않았어도 신고는 들어감
            ids.append(await report(client, f"qa-{uuid.uuid4().hex}"))
            await drain()
            assert failures(caplog) == ["UndefinedFunctionError", "UndefinedTableError"]  # 답변의 기록을 잃은 것은 아님
            for feedback_id in ids:
                shown = await client.get(f"/admin/v1/feedback/{feedback_id}", headers=headers(LOGIN["admin"]))
                assert shown.status_code == 200 and shown.json()["answer_trace_id"] is None
        finally:
            await conn.execute(f"BEGIN; SET LOCAL ROLE rag_db_migrator; {forward} COMMIT")
    app_account(run)


def test_the_reviewer_sees_the_number_and_a_report_that_was_not_linked_has_none(app_account):
    async def run(client, conn):
        await apply_increment(conn, "20261221_01_rag_app_feedback_ontology_update")  # 처리(PATCH)의 칸별 권한
        trace_id = (await ask(client))["trace_id"]
        await drain()
        ids = [await report(client, trace_id), await report(client, trace_id, who="hr")]
        for feedback_id, want in zip(ids, (trace_id, None), strict=True):
            path = f"/admin/v1/feedback/{feedback_id}"
            assert (await client.get(path, headers=headers(LOGIN["admin"]))).json()["answer_trace_id"] == want
            changed = await client.patch(path, headers=headers(LOGIN["admin"]), json={"review_status": "in_review"})
            assert changed.status_code == 200 and changed.json()["answer_trace_id"] == want
    app_account(run)
