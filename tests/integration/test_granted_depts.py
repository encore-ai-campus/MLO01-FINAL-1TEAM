"""한시로 열린 부서(23차 105 ~ 122줄)가 실제 두 앱의 모든 길에서 B급 읽기에만 듣는지. 실제 PostgreSQL + `rag_app` · `rag_pipeline`."""
import asyncio
import os

import asyncpg
import pytest
from integration_common import keep_process_dictionary  # noqa: F401 (저절로 도는 fixture)
from test_account_end_date import TODAY, clock
from test_api_rate_limits import isolated_db
from test_company_view_rules import DOCS, KEY, PEOPLE, Asker, both_apps, save, seed
from view_rules import COMPANIES

from rag_api import main as api_main
from rag_api.knowledge_engine.pg_backend import build_pg_search
from rag_api.shared.config import Config
from rag_shared.account_state import granted_depts
from rag_shared.current_version import today_kst
from rag_shared.policy.protection import Gate
from readers import default_reader


async def lend(owner, name: str, dept: str, start: int = 0, end: int | None = 3) -> None:
    """오늘(한국)에서 며칠 뒤부터 며칠 뒤까지. 끝이 None 이면 표에 빈 끝날."""
    await owner.execute(f"INSERT INTO user_dept_grant (user_id, dept_code, valid_from, valid_until) VALUES ($1, $2, {TODAY} + $3::int, {TODAY} + $4::int)", PEOPLE[name].user_id, dept, start, end)


@pytest.mark.parametrize("company", [None, "겸직 부서는 사규만", "참고 사례는 인사팀만"])
def test_grade_b_opens_on_every_path_of_reading_and_nothing_else_changes(monkeypatch, company):
    """검색 · 답변 · 고른 문서 · 원문 · 지난 판 · 이전 자료 · 용어 · 흐름도 · 신고 · 관리 · 올리기. A급은 글도 제목도 안 나오고 관리와 올리기는 그대로."""
    async def run():
        async with both_apps(monkeypatch) as (owner, client, intake):
            if company:
                await save(client, KEY, COMPANIES[company])
            for name, dept in (("emp_fin", "HR"), ("mgr_fin", "HR"), ("new_hr", "LGL")):
                await owner.execute("DELETE FROM user_dept_grant")
                before = await Asker(owner, client, intake, name).everything()
                await lend(owner, name, dept)
                after = await Asker(owner, client, intake, name).everything()
                new = {doc for doc, (_, level, depts, _kind) in DOCS.items() if level == "B" and dept in depts}
                assert new - before.opened and (after.opened, after.found) == (before.opened | new, before.found | new), name
                assert after.uploadable == before.uploadable, name
                for doc in DOCS.keys() - after.opened:
                    assert not after.told(doc), (name, doc, after.told(doc))
                for doc in new:
                    assert {"검색", "답변", "이전 자료", f"원문 {doc}", f"지난 판 {doc}", f"비교 {doc}", f"용어 {doc}", f"지난 용어 {doc}", f"고른 문서 {doc}"} <= set(after.told(doc)), (name, doc)
                    assert [path for path in after.told(doc) if path.startswith("관리")] == [path for path in before.told(doc) if path.startswith("관리")], (name, doc)
            # 인사팀을 한시로 받은 재무팀 부서 관리자가 인사팀장의 일을 하지 못함(23차 122줄)
            await lend(owner, "mgr_fin", "HR")
            assert (await client.get("/admin/v1/accounts", headers={"x-actor": "mgr_fin"})).status_code == 403
            assert (await client.get("/admin/v1/accounts", headers={"x-actor": "mgr_hr"})).status_code == 200
    asyncio.run(run())


def test_a_cited_document_of_a_lent_department_stays_in_the_report(monkeypatch):
    async def run():
        async with both_apps(monkeypatch) as (owner, client, _):
            async def stored() -> list:
                r = await client.post("/api/v1/feedback", headers={"x-actor": "emp_fin"}, json={
                    "feedback_type": "error_report", "question": "출장비", "cited_chunk_ids": ["V-HR-B::v2.0::c001", "V-HR-B::v1.0::c001", "V-HR-A::v2.0::c001"]})
                return await owner.fetchval("SELECT cited_chunk_ids FROM answer_feedback WHERE feedback_id = $1::text::uuid", r.json()["feedback_id"])
            assert await stored() == [None] * 3
            await lend(owner, "emp_fin", "HR")
            assert await stored() == ["V-HR-B::v2.0::c001", "V-HR-B::v1.0::c001", None]
    asyncio.run(run())


def test_older_versions_open_in_the_archive_and_in_a_report_under_review(monkeypatch):
    """지난 판은 그 판의 머리말로 한 번 더 봄. 검수할 신고의 범위는 넓어지지 않고(주 부서), 검수하는 신고 안의 인용만 읽음."""
    async def run():
        async with both_apps(monkeypatch) as (owner, client, _):
            fid = await owner.fetchval("INSERT INTO answer_feedback (user_id, dept_code, feedback_type, query_text, cited_chunk_ids, cited_version_ids, created_at)"
                                       " SELECT $1, 'FIN', 'error_report', '신고', array_agg(v.doc_id || '::' || v.doc_version || '::c001' ORDER BY v.doc_id, v.doc_version), array_agg(v.version_id ORDER BY v.doc_id, v.doc_version), now()"
                                       " FROM document_version v WHERE (v.doc_id, v.doc_version) IN (('V-FIN-B', 'v2.0'), ('V-HR-A', 'v1.0'), ('V-HR-B', 'v1.0'), ('V-HR-B', 'v2.0')) RETURNING feedback_id", PEOPLE["emp_fin"].user_id)

            async def seen() -> tuple:
                old = (await client.post("/api/v1/search/archive", headers={"x-actor": "mgr_fin"}, json={"query": "출장비 정산 기준", "limit": 20})).json()
                listed = {item["feedback_id"] for item in (await client.get("/admin/v1/feedback", headers={"x-actor": "mgr_fin"}, params={"limit": 50})).json()["feedback"]}
                cited = (await client.get(f"/admin/v1/feedback/{fid}", headers={"x-actor": "mgr_fin"})).json()["cited"]
                return sorted(hit["doc_version"] for hit in old["results"] if hit["doc_id"] == "V-HR-B"), [item["doc_id"] for item in cited], listed
            before = await seen()
            assert before[:2] == ([], ["V-FIN-B", None, None, None])
            await lend(owner, "mgr_fin", "HR")
            assert await seen() == (["v1.0", "v2.0"], ["V-FIN-B", None, "V-HR-B", "V-HR-B"], before[2])
    asyncio.run(run())


def test_the_dates_and_taking_it_back_hold_from_the_next_request(monkeypatch):
    async def run():
        async with both_apps(monkeypatch) as (owner, client, _):
            got = {}
            for label, start, end in (("어제까지", -3, -1), ("오늘까지", -3, 0), ("오늘부터", 0, 1), ("내일부터", 1, 3), ("끝날이 빈 줄", 0, None)):
                await owner.execute("DELETE FROM user_dept_grant")
                await lend(owner, "emp_fin", "HR", start, end)
                got[label] = (await client.get("/api/v1/documents/V-HR-B", headers={"x-actor": "emp_fin"})).status_code
            assert got == {"어제까지": 404, "오늘까지": 200, "오늘부터": 200, "내일부터": 404, "끝날이 빈 줄": 404}
            await lend(owner, "emp_fin", "HR")
            await owner.execute("UPDATE user_dept_grant SET revoked_at = now()")
            assert (await client.get("/api/v1/documents/V-HR-B", headers={"x-actor": "emp_fin"})).status_code == 404
    asyncio.run(run())


@pytest.mark.parametrize("at, want", [("2026-12-31 23:59:59+09", ["HR"]), ("2027-01-01 00:00:00+09", [])])
def test_the_day_is_the_korean_day_whatever_the_connection_says(at, want):
    async def run():
        async with isolated_db() as db:
            await seed(db.owner)
            await db.owner.execute("INSERT INTO user_dept_grant (user_id, dept_code, valid_from, valid_until) VALUES ($1, 'HR', '2026-12-01', '2026-12-31'), ($1, 'HR', '2026-12-30', '2026-12-31')",
                                   PEOPLE["emp_fin"].user_id)
            await clock(db.owner, at)
            for zone in ("UTC", "Asia/Seoul", "America/New_York"):
                conn = await asyncpg.connect(db.dsn("rag_app"), server_settings={"timezone": zone})
                assert await conn.fetchval(f"SELECT {granted_depts('u')} FROM user_account u WHERE user_id = $1", PEOPLE["emp_fin"].user_id) == want, zone
                await conn.close()
    asyncio.run(run())


def test_an_answer_does_not_leave_when_the_department_closed_meanwhile():
    """거둠과 자정은 막고, 그사이 새로 열린 부서는 막지 않음. 새로 열린 부서의 문서는 이 답에 쓰이지 않음."""
    async def run():
        async with isolated_db() as db:
            await seed(db.owner)
            async with asyncpg.create_pool(db.dsn("rag_app"), min_size=1, max_size=2) as pool:
                engine, out = build_pg_search(pool, None, Config(database_url="unused")).engine, {}
                for label, sql in (("그대로", "SELECT 1"), ("거둠", "UPDATE user_dept_grant SET revoked_at = now()"),
                                   ("자정이 지남", f"UPDATE user_dept_grant SET valid_from = {TODAY} - 5, valid_until = {TODAY} - 1"),
                                   ("새로 열림", f"INSERT INTO user_dept_grant (user_id, dept_code, valid_until) VALUES ('{PEOPLE['emp_fin'].user_id}', 'LGL', '2099-01-01')")):
                    await db.owner.execute("DELETE FROM user_dept_grant")
                    await lend(db.owner, "emp_fin", "HR")
                    who = default_reader(PEOPLE["emp_fin"].model_copy(update={"granted_depts": ["HR"]}))
                    still = await engine.watch(who, today=today_kst(), gate=Gate.DERIVE)
                    await db.owner.execute(sql)
                    out[label] = await still(["V-HR-B", "V-HR-A", "V-FIN-B", "V-LGL-B"])
                assert out == {"그대로": ["V-HR-B", "V-FIN-B"], "거둠": [], "자정이 지남": [], "새로 열림": ["V-HR-B", "V-FIN-B"]}
    asyncio.run(run())


def test_the_server_does_not_start_without_the_table(monkeypatch):
    async def run():
        async with both_apps(monkeypatch) as (owner, client, intake):
            assert client._transport.app.state.reads_dept_grants is True and not hasattr(intake._transport.app.state, "reads_dept_grants")
            monkeypatch.setenv("DATABASE_URL", os.environ["DATABASE_URL"].replace("rag_pipeline", "rag_app"))
            for change in ("REVOKE SELECT ON user_dept_grant FROM rag_app", "DROP TABLE user_dept_grant"):
                await owner.execute(change)
                app = api_main.create_app()
                with pytest.raises(RuntimeError, match="20261231_04"):
                    async with app.router.lifespan_context(app):
                        pass
    asyncio.run(run())
