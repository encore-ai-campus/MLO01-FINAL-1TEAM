"""피드백이 답변을 가리킬 때(계획 4.2): 본인 것만 이어지고, 받자마자 신고해도 이어지고, 기다리던 줄은 두 줄로 옮겨지고,
잇지 못하면 신고도 받지 않음(503). 앱은 실제 `rag_app` 권한."""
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
from test_answer_record import app_account, ask, counts, rows, set_mode, set_policy  # noqa: F401
from test_api_search import _requester  # noqa: F401  (autouse 고정물)

from rag_api.feedback import service
from rag_api.qa import trail_store


async def report(client, trace_id, who="fin", **body):
    response = await client.post("/api/v1/feedback", headers=headers(LOGIN[who]),
                                 json={"feedback_type": "error_report", "question": "출장비 정산 기준", "answer_trace_id": trace_id, **body})
    assert response.status_code == 201, response.text
    return response.json()["feedback_id"]


async def turned_away(client, conn, caplog, trace_id, **body):
    """잇지 못한 신고: 503 이고 신고 줄이 늘지 않음. 로그는 응답의 trace_id 로 찾고, 글에 답변 번호가 있음."""
    count = "SELECT count(*) FROM answer_feedback"
    before = await conn.fetchval(count)
    response = await asyncio.wait_for(client.post("/api/v1/feedback", headers=headers(LOGIN["fin"]), json={
        "feedback_type": "error_report", "question": "출장비 정산 기준", "answer_trace_id": trace_id, **body}), 5)  # 상한이 없어지면 멈추지 말고 실패
    assert response.status_code == 503, response.text
    error = response.json()["error"]
    assert (error["code"], error["message"]) == ("SERVICE_UNAVAILABLE", "잠시 뒤 다시 시도해 주세요.")
    assert await conn.fetchval(count) == before
    line = [r for r in caplog.records if getattr(r, "event", None) == "feedback.link_failed"][-1]
    assert line.trace_id == error["trace_id"] != trace_id and trace_id in line.getMessage()


def failures(caplog):
    """잇기 실패. 감사를 잃은 것은 아니므로 `audit.write_failed` 는 나지 않음."""
    assert record.failures(caplog) == []
    return record.failures(caplog, "feedback.link_failed")


async def linked(conn, feedback_id):
    return await conn.fetchval("SELECT trace_id FROM answer_feedback WHERE feedback_id = $1::text::uuid", feedback_id)


@pytest.mark.parametrize("mode", ["all", "feedback_only"])
def test_feedback_is_linked_to_the_answer_of_the_same_person(app_account, caplog, mode):
    async def run(client, conn):
        await set_mode(client, conn, mode)
        first, other = (await ask(client))["trace_id"], (await ask(client))["trace_id"]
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


def test_a_waiting_answer_of_an_older_application_is_still_moved(app_account, caplog):
    """`versions.llm` 이 없던 때의 줄(증분 20261231_07 전, 또는 증분과 앱 사이)도 피드백이 오면 기록과 감사가 남음."""
    async def run(client, conn):
        await set_mode(client, conn, "feedback_only")
        trace_id = (await ask(client))["trace_id"]
        assert await conn.fetchval("UPDATE answer_pending SET run = run #- '{versions,llm}' RETURNING run -> 'versions' ? 'llm'") is False
        assert await linked(conn, await report(client, trace_id)) == trace_id
        audit, run_row = await rows(conn, trace_id)
        assert audit and set(json.loads(run_row["r"])["versions"]) == {"dictionary", "code", "prompt", "embedding", "data", "policy"}
        assert await counts(conn) == {"audit": 1, "run": 1, "pending": 0} and failures(caplog) == []
    app_account(run)


def hold_the_save(monkeypatch) -> tuple[asyncio.Event, asyncio.Event]:
    """답변을 저장하기 바로 앞에서 멈춤. 돌려주는 것은 그 자리에 왔다는 것과 풀기."""
    at, go_on, save = asyncio.Event(), asyncio.Event(), trail_store._save

    async def held(*args):
        at.set()
        await go_on.wait()
        await save(*args)
    monkeypatch.setattr(trail_store, "_save", held)
    return at, go_on


@pytest.mark.parametrize("mode", ["all", "feedback_only"])
@pytest.mark.parametrize("reports", [1, 4])
def test_the_answer_goes_out_after_its_record_so_a_report_right_away_is_linked(app_account, caplog, monkeypatch, mode, reports):
    async def run(client, conn):
        await set_mode(client, conn, mode)
        at, go_on = hold_the_save(monkeypatch)
        asking = asyncio.create_task(ask(client))
        await asyncio.wait_for(at.wait(), 5)
        answered, _ = await asyncio.wait({asking}, timeout=0.5)
        go_on.set()
        assert not answered  # 저장이 끝나기 전에는 응답이 나오지 않음
        trace_id = (await asking)["trace_id"]
        ids = await asyncio.gather(*(report(client, trace_id) for _ in range(reports)))
        assert [await linked(conn, i) for i in ids] == [trace_id] * reports
        assert await counts(conn) == {"audit": 1, "run": 1, "pending": 0} and failures(caplog) == []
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
        assert await linked(conn, await report(client, None)) is None
        await set_mode(client, conn, "off")
        assert await linked(conn, await report(client, trace_id)) is None
        assert await counts(conn) == {"audit": 0, "run": 0, "pending": 1}  # 옮기지 않음. 다음 정리가 지움
    app_account(run)


def test_rows_that_waited_are_moved_after_the_company_switched_to_all(app_account):
    async def run(client, conn):
        await set_mode(client, conn, "feedback_only")
        trace_id = (await ask(client))["trace_id"]
        await set_mode(client, conn, "all")
        assert await linked(conn, await report(client, trace_id)) == trace_id
        assert await counts(conn) == {"audit": 1, "run": 1, "pending": 0}
    app_account(run)


def test_an_answer_older_than_the_waiting_time_is_not_taken_even_before_the_nightly_job(app_account):
    async def run(client, conn):
        await set_mode(client, conn, "feedback_only", pending_hours=2)
        old, fresh = (await ask(client))["trace_id"], (await ask(client))["trace_id"]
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
def test_the_report_is_refused_when_moving_fails(app_account, caplog, why):
    broken, repaired, code = BREAK[why]

    async def run(client, conn):
        await set_mode(client, conn, "feedback_only")
        trace_id = (await ask(client))["trace_id"]
        await conn.execute(broken)
        try:
            await turned_away(client, conn, caplog, trace_id, comment="금액이 틀려요")
        finally:
            await conn.execute(repaired)
        assert failures(caplog) == [code]
        uid = await conn.fetchval("SELECT user_id::text FROM user_account WHERE login_id = $1", LOGIN["fin"])
        assert uid not in caplog.text and "금액이 틀려요" not in caplog.text
        assert await counts(conn) == {"audit": 0, "run": 0, "pending": 1}  # 임시 줄은 그대로
        assert await linked(conn, await report(client, trace_id)) == trace_id
        assert await counts(conn) == {"audit": 1, "run": 1, "pending": 0} and failures(caplog) == [code]
    app_account(run)


async def pool_is_clean(client, pid) -> bool:
    """상한이 문장 도중에 끊은 연결이 풀에 돌아와 있고, 풀의 연결이 모두 다시 쓸 만한지."""
    pool = client._transport.app.state.pool
    async with asyncio.timeout(5):
        conns = [await pool.acquire() for _ in range(pool.get_size())]
    try:
        assert not [c for c in conns if c.is_in_transaction()] and [await c.fetchval("SELECT 1") for c in conns] == [1] * len(conns)
        return pid in [c.get_server_pid() for c in conns]
    finally:
        for c in conns:
            await pool.release(c)


@pytest.mark.parametrize(("mode", "blocker"), [
    ("feedback_only", "SELECT FROM answer_pending FOR UPDATE"),
    ("feedback_only", "LOCK TABLE answer_run IN ACCESS EXCLUSIVE MODE"),
    ("all", "LOCK TABLE answer_pending IN ACCESS EXCLUSIVE MODE")])
def test_the_report_is_refused_soon_when_the_record_is_locked(app_account, caplog, test_dsn, monkeypatch, mode, blocker):
    monkeypatch.setattr(trail_store, "LINK_LIMIT_S", 0.3)
    pids, move = [], trail_store._move

    async def moving(conn, *args):
        pids.append(conn.get_server_pid())
        return await move(conn, *args)
    monkeypatch.setattr(trail_store, "_move", moving)

    async def run(client, conn):
        await set_mode(client, conn, mode)
        trace_id = (await ask(client))["trace_id"]
        before = await counts(conn)
        holder = await asyncpg.connect(test_dsn)
        try:
            async with holder.transaction():
                await holder.execute(blocker)
                started = time.monotonic()
                await turned_away(client, conn, caplog, trace_id)
                assert time.monotonic() - started < 1.5
        finally:
            await holder.close()
        assert await pool_is_clean(client, pids[0]) and failures(caplog) == ["TimeoutError"]
        assert await counts(conn) == before  # 응답 뒤에 따로 옮기지 않음
        assert await linked(conn, await report(client, trace_id)) == trace_id
        assert await counts(conn) == {"audit": 1, "run": 1, "pending": 0} and failures(caplog) == ["TimeoutError"]
        uid = await conn.fetchval("SELECT user_id FROM user_account WHERE login_id = $1", LOGIN["fin"])
        audit, _ = await rows(conn, trace_id)
        assert (audit["actor_user_id"], audit["ip_address"]) == (uid, "127.0.0.1")
    app_account(run)


def test_a_second_report_waits_for_the_first_and_both_are_linked(app_account, caplog, monkeypatch):
    monkeypatch.setattr(trail_store, "LINK_LIMIT_S", 5)
    moved, go_on, move = asyncio.Event(), asyncio.Event(), trail_store._move

    async def held(*args):
        done = await move(*args)
        if done:  # 줄을 옮긴 앞 신고만 커밋하기 전에 멈춤
            moved.set()
            await go_on.wait()
        return done
    monkeypatch.setattr(trail_store, "_move", held)

    async def run(client, conn):
        await set_mode(client, conn, "feedback_only")
        trace_id = (await ask(client))["trace_id"]
        async with asyncio.timeout(5):
            first = asyncio.create_task(report(client, trace_id))
            await moved.wait()
            second = asyncio.create_task(report(client, trace_id))
            while not await conn.fetchval("SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' AND query LIKE '%fn_take_answer_pending%'"):
                await asyncio.sleep(0.02)
            go_on.set()
            assert [await linked(conn, i) for i in await asyncio.gather(first, second)] == [trace_id] * 2
        assert await counts(conn) == {"audit": 1, "run": 1, "pending": 0} and failures(caplog) == []
    app_account(run)


def test_a_report_that_was_rolled_back_puts_the_moved_row_back(app_account, caplog, monkeypatch):
    """신고와 옮기기가 한 트랜잭션: 옮긴 뒤 신고를 넣다가 실패하면 옮긴 것도 되돌아감."""
    sql, moved, move = service.LINKED_INSERT_SQL, [], trail_store._move

    async def moving(*args):
        moved.append(await move(*args))
        return moved[-1]
    monkeypatch.setattr(trail_store, "_move", moving)

    async def run(client, conn):
        await set_mode(client, conn, "feedback_only")
        trace_id = (await ask(client))["trace_id"]
        with monkeypatch.context() as broken:
            broken.setattr(service, "LINKED_INSERT_SQL", sql.replace("RETURNING feedback_id", "RETURNING 1 / 0"))
            response = await client.post("/api/v1/feedback", headers=headers(LOGIN["fin"]),
                                         json={"feedback_type": "like", "question": "x", "answer_trace_id": trace_id})
        assert response.status_code == 500 and moved == [True] and record.failures(caplog, "request.error") == ["22012"]
        assert await conn.fetchval("SELECT count(*) FROM answer_feedback") == 0
        assert await counts(conn) == {"audit": 0, "run": 0, "pending": 1} and failures(caplog) == []
        assert await linked(conn, await report(client, trace_id)) == trace_id
    app_account(run)


def test_a_database_without_the_increment_takes_reports_only_while_recording_is_off(app_account, caplog):
    """8.1 을 계획의 순서로 넣을 때(APP 이 먼저, 설정 off)와 뺀 뒤: 신고 접수와 상세가 됨. 끄지 않으면 답변과 같이 503."""
    rollback = "".join((MIGRATIONS.parents[1] / f"proposals/v2.4/{name}.rollback.sql").read_text(encoding="utf-8") for name in ("index-profile", "answer-llm-version", "answer-record"))
    forward = (MIGRATIONS / "20261226_04_answer_record.sql").read_text(encoding="utf-8")

    async def run(client, conn):
        await conn.execute(f"BEGIN; SET LOCAL ROLE rag_db_migrator; {rollback} ALTER TABLE public.answer_feedback DROP COLUMN trace_id; COMMIT")
        try:
            await set_mode(client, conn, "off")
            feedback_id = await report(client, f"qa-{uuid.uuid4().hex}")
            assert failures(caplog) == []
            shown = await client.get(f"/admin/v1/feedback/{feedback_id}", headers=headers(LOGIN["admin"]))
            assert shown.status_code == 200 and shown.json()["answer_trace_id"] is None
            await set_mode(client, conn, "all")
            await turned_away(client, conn, caplog, f"qa-{uuid.uuid4().hex}")
            assert failures(caplog) == ["UndefinedFunctionError"]
        finally:
            await conn.execute(f"BEGIN; SET LOCAL ROLE rag_db_migrator; {forward} COMMIT")
            await apply_increment(conn, "20261231_07_answer_llm_version")
            await apply_increment(conn, "20261231_11_index_profile")
    app_account(run)


def test_the_reviewer_sees_the_number_and_a_report_that_was_not_linked_has_none(app_account):
    async def run(client, conn):
        await apply_increment(conn, "20261221_01_rag_app_feedback_ontology_update")  # 처리(PATCH)의 칸별 권한
        trace_id = (await ask(client))["trace_id"]
        ids = [await report(client, trace_id), await report(client, trace_id, who="hr")]
        for feedback_id, want in zip(ids, (trace_id, None), strict=True):
            path = f"/admin/v1/feedback/{feedback_id}"
            assert (await client.get(path, headers=headers(LOGIN["admin"]))).json()["answer_trace_id"] == want
            changed = await client.patch(path, headers=headers(LOGIN["admin"]), json={"review_status": "in_review"})
            assert changed.status_code == 200 and changed.json()["answer_trace_id"] == want
    app_account(run)


# --- 답변의 근거가 검수자에게 새지 않는지(22차 1-2 · 37줄) -----------------------------------------------------


async def stored(conn, feedback_id) -> tuple[list, list]:
    row = await conn.fetchrow("SELECT cited_chunk_ids, cited_version_ids FROM answer_feedback WHERE feedback_id = $1::text::uuid", feedback_id)
    assert len(row["cited_chunk_ids"]) == len(row["cited_version_ids"])
    return row["cited_chunk_ids"], row["cited_version_ids"]


async def answer_with(conn, trace_id: str, docs: dict[str, tuple[str, bool]], who="fin") -> str:
    """그 사람이 받은 답변의 기록. 문서 → (답한 때의 등급, 화면에 보였는지)."""
    versions = dict(await conn.fetch("SELECT doc_id, current_version_id FROM document"))
    detail = {"trace_id": trace_id, "answered_at": "2026-12-27T10:00:00.000+09:00", "result": "answered", "llm": "local", "docs": [
        {"doc_id": doc, "version_id": str(versions.get(doc) or uuid.uuid4()), "security_level": level, "shown": shown, "sent": True} for doc, (level, shown) in docs.items()]}
    await conn.execute("INSERT INTO auth_audit_log (action, actor_user_id, detail_json) SELECT 'qa_answer', user_id, $2::jsonb FROM user_account WHERE login_id = $1",
                       LOGIN[who], json.dumps(detail))
    return trace_id


@pytest.mark.parametrize("docs", [
    {"T-FIN": ("B", True)}, {"T-ALL": ("A", True)}, {"GONE": ("A", True)}, {"T-ALL": ("C", True), "T-PUB": ("D", True)},
    {"T-FIN": ("B", False)},                          # 화면에 보이지 않은 근거
    {"T-HR": ("B", True), "T-ALL": ("C", True)},
])
def test_a_source_left_out_of_the_report_is_kept_by_its_version(app_account, docs):
    """등급과 회사 설정을 보지 않고 판만 적음. 누구에게 답변을 가릴지는 읽을 때 정함."""
    async def run(client, conn):
        await set_policy(client, conn, "document_view_permissions", hide_answers_citing_levels=["B", "C"])
        trace_id = await answer_with(conn, f"qa-{uuid.uuid4().hex}", docs)
        shown = [uuid.UUID(d["version_id"]) for d in json.loads(await conn.fetchval(
            "SELECT detail_json->>'docs' FROM auth_audit_log WHERE detail_json->>'trace_id' = $1", trace_id)) if d["shown"]]
        doc = "T-HR" if "T-HR" in docs else "T-PUB"  # 지금 못 읽어도 답변이 보인 판이면 번호로 남음
        ids, versions = await stored(conn, await report(client, trace_id, cited_chunk_ids=[f"{doc}::v1.0::c001"]))
        cited = await conn.fetchval("SELECT current_version_id FROM document WHERE doc_id = $1", doc)
        left_out = [version for version in shown if version != cited]
        assert (ids, versions) == ([f"{doc}::v1.0::c001", *[None] * len(left_out)], [cited, *left_out])
        ids, versions = await stored(conn, await report(client, trace_id, who="eng", cited_chunk_ids=["T-HR::v1.0::c001"]))
        assert ids == versions == [None]  # 남이 받은 답변은 근거가 되지 않음. 못 읽는 것은 있든 없든 판도 적지 않음
        for number, who in ((None, "fin"), (trace_id, "hr")):  # 이어지지 않은 신고는 서버가 확인할 것이 없음, 남의 답변
            assert await stored(conn, await report(client, number, who=who, cited_chunk_ids=[])) == ([], [])
    app_account(run)


def test_a_report_whose_sources_cannot_be_read_is_refused(app_account, caplog, monkeypatch):
    async def fails(*args):
        raise RuntimeError

    async def run(client, conn):
        trace_id = await answer_with(conn, f"qa-{uuid.uuid4().hex}", {"T-ALL": ("C", True)})
        for name in ("got_answer", "shown_docs"):
            with monkeypatch.context() as broken:
                broken.setattr(trail_store, name, fails)
                await turned_away(client, conn, caplog, trace_id, cited_chunk_ids=["T-ALL::v1.0::c001"])
        assert failures(caplog) == ["RuntimeError"] * 2 and await conn.fetchval("SELECT count(*) FROM answer_feedback") == 0
        feedback_id = await report(client, trace_id, cited_chunk_ids=[])  # 다시 보내면 이어지고 빠진 근거의 판도 남음
        version = await conn.fetchval("SELECT current_version_id FROM document WHERE doc_id = 'T-ALL'")
        assert await linked(conn, feedback_id) == trace_id and await stored(conn, feedback_id) == ([None], [version])
    app_account(run)
