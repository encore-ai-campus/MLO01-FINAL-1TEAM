"""`quarterly_overdue`: 기한이 이번 분기 첫날보다 앞인 현행 문서에 할 일과 표시를 함께 열고, 그렇지 않게 된 문서의 할 일은 닫음(실제 PG · `rag_pipeline`)."""
import asyncio
import json
import random
from datetime import date, datetime, time, timedelta

import asyncpg
import pytest
from fakes import settings_snapshot
from integration_common import FakeEmbedder, apply_increment
from jobs_common import caller, wait_blocked
from test_api_documents_admin import DOCS, _as, _insert_doc, _insert_ver, _make_app, _seed_users
from test_api_rate_limits import FIN, http, isolated_db, role_pool
from test_pipeline_management import prepare
from test_retrieve import cfg, user

from readers import default_reader
from rag_api.documents.admin import mutations
from rag_api.knowledge_engine.pg_backend import build_pg_search
from rag_api.rules import values
from rag_pipeline.jobs import __main__ as jobs, overdue
from rag_shared.current_version import KST, today_kst
from rag_shared.policy_settings import DEFAULTS, parse_setting
from rag_shared.review_cycle import add_months, review_overdue
from rag_shared.sql import Sql

TODAY = date(2027, 2, 10)  # 이번 분기 첫날은 2027-01-01. 기본 6개월이라 기준 날짜가 2026-07-01 앞이면 대상
HEAD = "---\ndoc_id: {}\nchapter_id: {}\nreview_reason: low_confidence\n---\n"
STATE_SQL = """
SELECT d.is_admin_review_needed, d.review_reason,
       (SELECT array_agg(status ORDER BY created_at, status) FROM review_task WHERE target_id = d.doc_id AND task_type = 'quarterly_overdue')
FROM document d WHERE d.doc_id = $1
"""
NONE, OPENED = (False, None, None), (True, "quarterly_overdue", ["pending"])


@pytest.fixture(autouse=True)
def fixed_day(monkeypatch):
    monkeypatch.setattr(overdue, "today_kst", lambda: TODAY)


def at(day: str, hour=12) -> datetime:
    return datetime.fromisoformat(day).replace(hour=hour, tzinfo=KST)


async def _seed(owner, doc_id, published, *, chapter="ch02", current=True, end=None, uploaded=True, **document):
    await _insert_doc(owner, doc_id, doc_id, **document)
    return await _insert_ver(owner, doc_id, "v1.0", "active" if current else "archived", head=HEAD.format(doc_id, chapter),
                             created_at=published, current=current, end=end, uploaded=uploaded)


async def _states(owner, *doc_ids):
    return [tuple(await owner.fetchrow(STATE_SQL, d)) for d in doc_ids]


async def _cycle(owner, **changes):
    value = DEFAULTS["document_review_cycle"].model_dump(mode="json") | changes
    await owner.execute("INSERT INTO system_setting (setting_key, setting_value) VALUES ('document_review_cycle', $1::jsonb)"
                        " ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value", json.dumps(value))


def test_opens_documents_due_before_the_quarter_once(monkeypatch, capsys):
    async def go():
        async with isolated_db() as db:
            owner, call = db.owner, caller(db, monkeypatch, capsys)
            await _seed_users(owner)
            await _seed(owner, "OD-BEFORE", at("2026-06-30", 23))                         # 기한 12-30
            await _seed(owner, "OD-FIRST", at("2026-07-01", 0))                            # 기한이 분기 첫날: 아직(DB 의 UTC 로는 전날)
            await _seed(owner, "OD-YEARS", at("2020-01-01"), pack="benchmark", doc_type="benchmark_reference")  # 외부 참고 사례는 점검하지 않음
            await _seed(owner, "OD-CH01", at("2026-06-30"), chapter="ch01")                # 12개월
            await _seed(owner, "OD-VERIFIED", at("2025-01-01"), last_verified_at=at("2026-09-01"))
            await _seed(owner, "OD-BADGED", at("2026-07-15"))                              # 배지는 붙었지만 이번 분기에 지남
            await _seed(owner, "OD-ENDED", at("2025-01-01"), end=date(2027, 2, 9))         # 어제 끝났는데 아직 닫히지 않음
            await _seed(owner, "OD-CLOSED", at("2025-01-01"), current=False)
            await _seed(owner, "OD-REASON", at("2025-01-01"), review_needed=True, review_reason="low_confidence")
            await _insert_ver(owner, "OD-REASON", "v1.1", "pending_review", head=HEAD.format("OD-REASON", "ch02"))
            before = await owner.fetchval("SELECT count(*) FROM auth_audit_log")
            assert await call("quarterly_overdue") == (jobs.OK, 2, 0)
            assert await _states(owner, "OD-BEFORE", "OD-YEARS") == [OPENED, NONE]
            assert await _states(owner, "OD-FIRST", "OD-CH01", "OD-VERIFIED", "OD-BADGED", "OD-ENDED", "OD-CLOSED") == [NONE] * 6
            assert await _states(owner, "OD-REASON") == [(True, "low_confidence", ["pending"])]  # 검수 대기 판의 사유가 앞섬
            assert {r[0] for r in await owner.fetch("SELECT target_dept_owner FROM review_task")} == {"FIN"}
            assert await call("quarterly_overdue") == (jobs.OK, 0, 0)
            # 다음 분기 첫날: 그사이 기한이 지난 것만 더
            monkeypatch.setattr(overdue, "today_kst", lambda: date(2027, 3, 31))
            assert await call("quarterly_overdue") == (jobs.OK, 0, 0)
            monkeypatch.setattr(overdue, "today_kst", lambda: date(2027, 4, 1))
            assert await call("quarterly_overdue") == (jobs.OK, 3, 0)
            assert await _states(owner, "OD-FIRST", "OD-BADGED", "OD-VERIFIED") == [OPENED] * 3
            assert await owner.fetchval("SELECT count(*) FROM auth_audit_log") == before
    asyncio.run(go())


def test_closed_documents_lose_the_task_and_reopened_ones_get_it_back(monkeypatch, capsys):
    async def go():
        async with isolated_db() as db:
            owner, call = db.owner, caller(db, monkeypatch, capsys)
            await _seed_users(owner)
            old = at("2025-01-01")
            vid = await _seed(owner, "OD-1", old)
            await _seed(owner, "OD-2", old, review_needed=True, review_reason="low_confidence")
            pending = await _insert_ver(owner, "OD-2", "v1.1", "pending_review", head=HEAD.format("OD-2", "ch02"))
            await _seed(owner, "OD-3", old)  # 종료일은 지났고 `expire_due` 는 아직
            assert await call("quarterly_overdue") == (jobs.OK, 3, 0)
            await owner.execute("UPDATE document SET current_version_id = NULL WHERE doc_id IN ('OD-1', 'OD-2')")
            await owner.execute("UPDATE document_version SET effective_to = '2027-02-09' WHERE doc_id = 'OD-3'")
            assert await call("quarterly_overdue") == (jobs.OK, 3, 0)
            assert await _states(owner, "OD-1", "OD-2", "OD-3") == [
                (False, None, ["revoked"]), (True, "low_confidence", ["revoked"]), (False, None, ["revoked"])]
            assert await owner.fetchval("SELECT bool_and(decided_by IS NULL AND decided_at IS NOT NULL) FROM review_task WHERE task_type = 'quarterly_overdue'")
            assert await call("quarterly_overdue") == (jobs.OK, 0, 0)
            await owner.execute("UPDATE document SET current_version_id = $1 WHERE doc_id = 'OD-1'", vid)
            assert await call("quarterly_overdue") == (jobs.OK, 1, 0)
            assert await _states(owner, "OD-1") == [(True, "quarterly_overdue", ["revoked", "pending"])]
            assert pending
    asyncio.run(go())


def test_the_saved_cycle_opens_and_closes_and_a_person_can_close_too(monkeypatch, capsys):
    async def go():
        async with isolated_db() as db, role_pool(db, "rag_app") as app:
            owner, call = db.owner, caller(db, monkeypatch, capsys)
            await prepare(owner)
            await apply_increment(owner, "20261209_01_review_task_update_grant")
            await _seed_users(owner)
            await _seed(owner, "OD-A", at("2026-06-01"))
            await _seed(owner, "OD-B", at("2026-10-01"))
            await _cycle(owner, default_months=12)
            assert await call("quarterly_overdue") == (jobs.OK, 0, 0)
            await _cycle(owner, default_months=1)
            assert await call("quarterly_overdue") == (jobs.OK, 2, 0)
            await _cycle(owner, default_months=12)  # 늘리면 닫히고, 되돌리면 새로 열림
            before = await owner.fetchval("SELECT count(*) FROM auth_audit_log")
            assert await call("quarterly_overdue") == (jobs.OK, 2, 0)
            assert await _states(owner, "OD-A", "OD-B") == [(False, None, ["revoked"])] * 2
            assert await owner.fetchval("SELECT count(*) FROM auth_audit_log") == before
            await _cycle(owner, default_months=1)
            assert await call("quarterly_overdue") == (jobs.OK, 2, 0)
            assert await _states(owner, "OD-A", "OD-B") == [(True, "quarterly_overdue", ["revoked", "pending"])] * 2
            async with http(_make_app(app)) as client:
                verified = await client.post(f"{DOCS}/OD-A/verify", headers=_as("fin"))
                assert verified.status_code == 200 and verified.json()["review_reason"] is None
            assert await _states(owner, "OD-A") == [(False, None, ["revoked", "approved"])]
            await _cycle(owner)
            assert await call("quarterly_overdue") == (jobs.OK, 1, 0)  # 확인한 OD-A 는 그대로, 기한이 뒤로 간 OD-B 는 닫힘
            assert await _states(owner, "OD-A", "OD-B") == [(False, None, ["revoked", "approved"]), (False, None, ["revoked", "revoked"])]
            # CHECK 를 거치지 않고 들어온 틀린 값
            await owner.execute("ALTER TABLE system_setting DROP CONSTRAINT chk_system_setting_document_review_cycle")
            await _cycle(owner, default_months=0)
            assert (await call("quarterly_overdue"))[0] == jobs.MISCONFIGURED
    asyncio.run(go())


@pytest.mark.parametrize("job_first", [True, False])
def test_verifying_at_the_same_moment_leaves_no_half_state(monkeypatch, capsys, job_first):
    async def go():
        async with isolated_db() as db, role_pool(db, "rag_app") as app:
            owner, call = db.owner, caller(db, monkeypatch, capsys)
            await prepare(owner)
            await apply_increment(owner, "20261209_01_review_task_update_grant")
            await _seed_users(owner)
            await _seed(owner, "OD-RACE", at("2025-01-01"))
            monkeypatch.setattr(mutations, "today_kst", lambda: TODAY)
            other = await asyncpg.connect(db.dsn("postgres"))

            async def waiting(n):
                async with asyncio.timeout(10):
                    while await owner.fetchval("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()"
                                               " AND wait_event_type = 'Lock'") < n:
                        await asyncio.sleep(0.02)
            try:
                async with http(_make_app(app)) as client:
                    verify = lambda: client.post(f"{DOCS}/OD-RACE/verify", headers=_as("fin"))  # noqa: E731
                    async with other.transaction():
                        await other.execute("SELECT 1 FROM document WHERE doc_id = 'OD-RACE' FOR UPDATE")
                        first = asyncio.create_task(call("quarterly_overdue") if job_first else verify())
                        await waiting(1)
                        second = asyncio.create_task(verify() if job_first else call("quarterly_overdue"))
                        await waiting(2)
                    got = await asyncio.gather(first, second)
                    job, response = got if job_first else reversed(got)
                    assert response.status_code == 200, response.text
                    assert job == (jobs.OK, int(job_first), 0)
                    assert await _states(owner, "OD-RACE") == [(False, None, ["approved"] if job_first else None)]
            finally:
                await other.close()
    asyncio.run(go())


def test_a_new_version_closes_the_task_and_a_task_still_due_survives_the_quarter(monkeypatch, capsys):
    async def go():
        async with isolated_db() as db:
            owner, call = db.owner, caller(db, monkeypatch, capsys)
            await _seed_users(owner)
            old = await _seed(owner, "OD-NEW", at("2025-01-01"))
            await _seed(owner, "OD-NEW-R", at("2025-01-01"), review_needed=True, review_reason="low_confidence")
            await _insert_ver(owner, "OD-NEW-R", "v1.1", "pending_review", head=HEAD.format("OD-NEW-R", "ch02"))
            await _seed(owner, "OD-KEEP", at("2025-01-01"))
            assert await call("quarterly_overdue") == (jobs.OK, 3, 0)
            await owner.execute("UPDATE document_version SET version_status = 'archived' WHERE version_id = $1", old)
            await _insert_ver(owner, "OD-NEW", "v2.0", "active", head=HEAD.format("OD-NEW", "ch02"), created_at=at("2027-02-09"), current=True, uploaded=True)
            await owner.execute("UPDATE document SET last_verified_at = $1 WHERE doc_id = 'OD-NEW-R'", at("2027-02-09"))
            assert await call("quarterly_overdue") == (jobs.OK, 2, 0)
            assert await _states(owner, "OD-NEW", "OD-NEW-R", "OD-KEEP") == [
                (False, None, ["revoked"]), (True, "low_confidence", ["revoked"]), OPENED]
            monkeypatch.setattr(overdue, "today_kst", lambda: date(2027, 4, 1))
            assert await call("quarterly_overdue") == (jobs.OK, 0, 0) and await _states(owner, "OD-KEEP") == [OPENED]
            monkeypatch.setattr(overdue, "today_kst", lambda: date(2027, 10, 1))  # 새 판의 기한 2027-08-09 도 지남
            assert await call("quarterly_overdue") == (jobs.OK, 2, 0)
            assert await _states(owner, "OD-NEW", "OD-KEEP") == [(True, "quarterly_overdue", ["revoked", "pending"]), OPENED]
    asyncio.run(go())


def test_a_held_or_failing_document_is_left_alone_and_the_rest_continue(monkeypatch, capsys):
    async def go():
        async with isolated_db() as db:
            owner, call = db.owner, caller(db, monkeypatch, capsys)
            await _seed_users(owner)
            for doc_id in ("OD-HELD", "OD-NEXT", "OD-STOP"):
                await _seed(owner, doc_id, at("2025-01-01"))
            # 표시를 고치다 실패하면 먼저 넣은 할 일도 되돌아감
            await owner.execute("""
                CREATE FUNCTION stop_a() RETURNS trigger LANGUAGE plpgsql AS $f$ BEGIN RAISE EXCEPTION 'stop'; END $f$;
                CREATE TRIGGER stop_a BEFORE UPDATE ON document FOR EACH ROW WHEN (NEW.doc_id = 'OD-STOP') EXECUTE FUNCTION stop_a()""")
            monkeypatch.setattr(jobs, "LOCK_TIMEOUT", "300ms")
            other = await asyncpg.connect(db.dsn("postgres"))
            try:
                async with asyncio.timeout(20), other.transaction():
                    await other.execute("SELECT 1 FROM document WHERE doc_id = 'OD-HELD' FOR UPDATE")
                    job = asyncio.create_task(call("quarterly_overdue"))
                    await wait_blocked(owner, "quarterly_overdue", job)
                    assert await job == (jobs.FAILED, 1, 2)
            finally:
                await other.close()
            assert await _states(owner, "OD-HELD", "OD-NEXT", "OD-STOP") == [NONE, OPENED, NONE]
            await owner.execute("DROP TRIGGER stop_a ON document")
            assert await call("quarterly_overdue") == (jobs.OK, 2, 0)
    asyncio.run(go())


def test_the_early_filter_finds_the_same_documents_and_skips_the_rest():
    """원문을 읽기 전에 거른 결과가, 모두 읽어 계산한 것과 같음."""
    async def go():
        async with isolated_db() as db:
            owner, pick = db.owner, random.Random(20261226)
            kinds, rows, opened = ["official_policy", "ojt_guide", "standard_template", "benchmark_reference"], {}, set()
            for i in range(120):
                doc_id, chapter, kind = f"RND-{i:03d}", pick.choice(["ch01", "ch02"]), pick.choice(kinds)
                # 분기 첫날에서 거꾸로 여러 달의 앞뒤 하루를 섞음
                day = lambda: add_months(date(2027, 1, 1), -pick.randint(0, 14)) + timedelta(days=pick.randint(-1, 1))  # noqa: E731
                created, verified = (datetime.combine(day(), time(pick.choice([0, 8, 23]), 59), KST) for _ in range(2))
                verified = pick.choice([None, verified])
                uploaded = pick.random() < 0.7
                vid = await _seed(owner, doc_id, created, chapter=chapter, doc_type=kind, last_verified_at=verified, uploaded=uploaded)
                if pick.random() < 0.3:
                    await owner.execute("INSERT INTO review_task (task_type, target_type, target_id, target_dept_owner)"
                                        " VALUES ('quarterly_overdue', 'document', $1, 'FIN')", doc_id)
                    opened.add(doc_id)
                rows[doc_id] = {"doc_type": kind, "last_verified_at": verified, "created_at": created, "head": HEAD.format(doc_id, chapter),
                                "source_intake_id": vid if uploaded else None}
            for _ in range(25):
                cycle = parse_setting("document_review_cycle", {"default_months": pick.randint(1, 14), "include_packs": pick.random() < 0.5, "expiry_notice_days": 30, "rules": [
                    {"doc_types": pick.sample(kinds, pick.randint(1, 2)), "chapters": pick.choice([[], ["ch01"]]), "months": pick.randint(1, 14)}
                    for _ in range(pick.randint(0, 2))]})
                due = {d: review_overdue(r, cycle, date(2027, 1, 1)) for d, r in rows.items()}
                want = {d: is_due for d, is_due in due.items() if is_due != (d in opened)}
                assert await overdue._mismatched(owner, overdue.Basis(cycle, TODAY), Sql("TRUE")) == want, cycle

            class Counted:
                async def fetch(self, *args):
                    self.rows = await owner.fetch(*args)
                    return self.rows
            conn = Counted()
            await overdue._mismatched(conn, overdue.Basis(DEFAULTS["document_review_cycle"], TODAY), Sql("TRUE"))
            late = sum(d in opened or max(t for t in (r["created_at"], r["last_verified_at"]) if t) < datetime(2026, 7, 1, tzinfo=KST)
                       for d, r in rows.items())
            assert 0 < len(conn.rows) == late < len(rows)
    asyncio.run(go())


def test_unpublishing_is_the_rejection_of_the_open_review(monkeypatch, capsys):
    """서비스 기획서 v2.0 137줄 "반려 시 비노출 처리": 급히 내리면 같은 트랜잭션에서 분기 점검이 반려로 닫힘. 검수 대기 판의 할 일은 그대로."""
    async def go():
        async with isolated_db() as db, role_pool(db, "rag_app") as app:
            owner, call = db.owner, caller(db, monkeypatch, capsys)
            await prepare(owner)
            await apply_increment(owner, "20261209_01_review_task_update_grant")
            await _seed_users(owner)
            monkeypatch.setattr(mutations, "today_kst", lambda: TODAY)
            for doc_id in ("OD-DOWN", "OD-WAIT", "OD-PLAIN"):
                await _seed(owner, doc_id, at("2026-12-01" if doc_id == "OD-PLAIN" else "2025-01-01"))
            await _insert_ver(owner, "OD-WAIT", "v1.1", "pending_review", head=HEAD.format("OD-WAIT", "ch02"))
            assert await call("quarterly_overdue") == (jobs.OK, 2, 0)
            async with http(_make_app(app)) as client:
                for doc_id, reason in (("OD-DOWN", None), ("OD-WAIT", "low_confidence"), ("OD-PLAIN", None)):
                    down = await client.post(f"{DOCS}/{doc_id}/unpublish", json={"reason": "더 쓰지 않음"}, headers=_as("fin"))
                    assert down.status_code == 200 and down.json()["review_reason"] == reason, down.text
            assert await _states(owner, "OD-DOWN", "OD-WAIT", "OD-PLAIN") == [
                (False, None, ["rejected"]), (True, "low_confidence", ["rejected"]), NONE]
            closed = await owner.fetch("SELECT decided_by, decision_note, decided_at IS NOT NULL FROM review_task WHERE task_type = 'quarterly_overdue'")
            assert [tuple(r) for r in closed] == [(FIN, None, True)] * 2  # 사유는 감사에만
            assert await owner.fetchval("SELECT count(*) FROM auth_audit_log WHERE action = 'doc_unpublish' AND detail_json ->> 'reason' = '더 쓰지 않음'") == 3
            assert await call("quarterly_overdue") == (jobs.OK, 0, 0)
    asyncio.run(go())


def test_the_task_the_due_day_and_the_badge_agree_on_what_the_company_uploaded(monkeypatch, capsys):
    """서비스 기획서 v2.0 55줄 "자사 사내 문서에만 적용", 이용 시나리오 128줄 `company_internal`: 회사가 올린 문서만. 팩으로 들어온 문서는
    회사가 고쳐 올린 뒤부터, 외부 참고 사례는 회사가 올려도 아님. 할 일 · 문서 관리의 기한과 표시 · 원문 배지 · 검색과 답변의 배지가 같은 답을 냄."""
    async def go():
        async with isolated_db() as db, role_pool(db, "rag_app") as app:
            owner, call = db.owner, caller(db, monkeypatch, capsys)
            await prepare(owner)
            await _seed_users(owner)
            monkeypatch.setattr(overdue, "today_kst", today_kst)  # 원문과 문서 관리가 보는 실제 오늘
            old, kinds = at("2020-01-01"), ("official_policy", "ojt_guide", "standard_template", "benchmark_reference")
            for kind in kinds:
                await _seed(owner, f"UP-{kind}", old, doc_type=kind)
                await _seed(owner, f"PACK-{kind}", old, doc_type=kind, uploaded=False)
            every = sorted(f"{origin}-{kind}" for origin in ("UP", "PACK") for kind in kinds)
            web = _make_app(app)
            web.state.engine, web.state.rules = build_pg_search(app, FakeEmbedder(), cfg()).engine, values.load()
            reader = default_reader(user("ACTIVE", "FIN"))

            async def reviewed(**changes) -> list[str]:
                """이 설정으로 점검하는 문서. 네 자리의 답이 다르면 실패."""
                cycle = DEFAULTS["document_review_cycle"].model_copy(update=changes)
                await _cycle(owner, **changes)
                web.state.settings_snapshot = settings_snapshot(departments={}, document_review_cycle=cycle)
                await call("quarterly_overdue")
                tasks = [d for d, state in zip(every, await _states(owner, *every), strict=True) if state[0]]
                async with http(web) as client:
                    managed = {d: (await client.get(f"{DOCS}/{d}", headers=_as("fin"))).json() for d in every}
                    opened = {d: (await client.get(f"/api/v1/documents/{d}", headers=_as("fin"))).json() for d in every}
                assert tasks == [d for d in every if managed[d]["verify_due_on"]] == [d for d in every if managed[d]["flags"]["unverified"]]
                assert tasks == [d for d in every if opened[d]["version_badge"] == "unverified"]
                # 검색과 답변은 이 함수의 결과로 배지를 붙임
                stale = await web.state.engine.unverified_doc_ids(every, reader, today=today_kst(), cycle=cycle)
                assert tasks == sorted(stale)
                return tasks

            own = ["UP-official_policy", "UP-ojt_guide", "UP-standard_template"]
            assert await reviewed() == own
            # 팩의 양식을 회사가 고쳐 올림: 게시한 지 오래되면 점검
            await owner.execute("UPDATE document_version SET version_status = 'archived' WHERE doc_id = 'PACK-standard_template'")
            await _insert_ver(owner, "PACK-standard_template", "v2.0", "active", head=HEAD.format("PACK-standard_template", "ch02"),
                              created_at=old, current=True, uploaded=True)
            assert await reviewed() == ["PACK-standard_template", *own]
            packs = [f"PACK-{kind}" for kind in ("official_policy", "ojt_guide", "standard_template")]
            assert await reviewed(include_packs=True) == sorted([*packs, *own])
            assert await reviewed() == ["PACK-standard_template", *own]
    asyncio.run(go())


def test_open_tasks_of_documents_no_longer_reviewed_are_closed(monkeypatch, capsys):
    """전에는 종류만 보아 팩의 문서에도 열렸음. 대상이 아니게 된 할 일은 다음 실행이 닫고 표시도 지움."""
    async def go():
        async with isolated_db() as db:
            owner, call = db.owner, caller(db, monkeypatch, capsys)
            await _seed_users(owner)
            for doc_id, uploaded in (("OD-PACK", False), ("OD-OWN", True)):
                await _seed(owner, doc_id, at("2025-01-01"), uploaded=uploaded, review_needed=True, review_reason="quarterly_overdue")
                await owner.execute("INSERT INTO review_task (task_type, target_type, target_id, target_dept_owner)"
                                    " VALUES ('quarterly_overdue', 'document', $1, 'FIN')", doc_id)
            assert await call("quarterly_overdue") == (jobs.OK, 1, 0)
            assert await _states(owner, "OD-PACK", "OD-OWN") == [(False, None, ["revoked"]), OPENED]
            assert await call("quarterly_overdue") == (jobs.OK, 0, 0)
    asyncio.run(go())
