"""마지막으로 게시돼 있던 판을 되살리면 문서의 지금 열람 값을 그대로 둠. 현행이 아닌 동안(내려 둠 · 종료일이 지남) 넓혔거나 부서를 옮겼으면
더 좁은 쪽(6.2, 증분 20261226_03).
내리기 · 접수는 `rag_app`, 종료 · 게시 · 되살리기는 `rag_pipeline` 의 실제 권한으로 지나감."""
import asyncio
import json
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta

import asyncpg
import httpx
import pytest
from fakes import FakeLLM
from integration_accounts import ACCOUNTS
from integration_common import FakeEmbedder, apply_increment
from requester import headers, install
from test_api_documents_admin import DOCS, _as, _insert_doc, _insert_ver, _make_app, _seed_users
from test_api_documents_restore import _apply_pr6_increments, _full_header
from test_api_rate_limits import http, isolated_db, role_pool
from test_pipeline_management import one
from test_restore_access import ACCESS, ROLLBACK, SECRET, _audits, _restore, _worker, tokenizer

from rag_pipeline.jobs.expiry import expire_document
from rag_pipeline.publish import point_to_version
from rag_shared.current_version import KST, current_predicate, today_kst
from rag_shared.sql import render
from rag_shared.version_header import split_header

__all__ = ["tokenizer"]
A_HR, B_HR, B_HR_LGL, B_FIN, ALL = ("A", ["HR"]), ("B", ["HR"]), ("B", ["HR", "LGL"]), ("B", ["FIN"]), ("C", ["ALL_EMP"])
INCREMENT = "20261226_03_narrow_document_access"
LAST = "SELECT last_published_version_id FROM document WHERE doc_id = $1"


def _head(doc_id, scope):
    return _full_header(doc_id, title=doc_id, dept="HR", level=scope[0], allowed=scope[1])


async def _doc(owner, doc_id, now, *heads, shown=False):
    """문서 하나와 판들(머리말 열람 값, 오래된 것부터). 마지막 판이 게시 중. 판 ID 목록을 돌려줌."""
    made = datetime.now(KST)
    await _insert_doc(owner, doc_id, doc_id, dept="HR", level=now[0], allowed=now[1], discoverable=shown)
    vids = []
    for n, head in enumerate(heads):
        live = n == len(heads) - 1
        vids.append(await _insert_ver(
            owner, doc_id, f"v1.{n}", "active" if live else "archived", head=head if isinstance(head, str) else _head(doc_id, head),
            body=f"## 제1조\n{SECRET} {n}번째 판\n", start=date(2026, 1 + n, 1), end=None if live else date(2026, 1 + n, 28),
            created_at=made - timedelta(days=20 - n), current=live, chunk_table="chunk" if live else "chunk_history"))
    return vids


class Desk:
    """관리자가 화면에서 하는 일(`rag_app`)과 워커(`rag_pipeline`)."""
    def __init__(self, owner, client, pipe, worker):
        self.owner, self.client, self.pipe, self.worker = owner, client, pipe, worker

    async def down(self, doc_id):
        r = await self.client.post(f"{DOCS}/{doc_id}/unpublish", json={"reason": "내림"}, headers=_as("admin"))
        assert r.status_code == 200, r.text

    async def acl(self, doc_id, *scopes):
        for level, depts in scopes:
            r = await self.client.patch(f"{DOCS}/{doc_id}/acl", json={"security_level": level, "allowed_depts": depts, "reason": "바꿈"}, headers=_as("company_admin"))
            assert r.status_code == 200, r.text

    async def back(self, doc_id, vid, who="company_admin"):
        return await _restore(self.client, "reactivate", doc_id, vid, None, who)

    async def work(self, res):
        assert res.status_code == 202, res.text
        await one(self.worker, self.pipe)
        done = (await self.client.get(res.json()["status_url"], headers=_as("admin"))).json()
        return done["state"], done["result_code"]

    async def publish(self, doc_id, vid):
        """다른 작업이 판을 게시한 것과 같은 포인터 이동(`rag_pipeline`)."""
        async with self.pipe.acquire() as conn, conn.transaction():
            await conn.execute("UPDATE document_version SET version_status = 'active', effective_to = NULL WHERE version_id = $1", vid)
            await conn.execute("UPDATE document SET current_version_id = $2 WHERE doc_id = $1", doc_id, vid)

    async def end(self, doc_id, days):
        """현행 판의 종료일을 오늘에서 `days` 일 뒤로."""
        await self.owner.execute("UPDATE document_version SET effective_to = $2 WHERE version_id = (SELECT current_version_id FROM document WHERE doc_id = $1)",
                                 doc_id, today_kst() + timedelta(days=days))

    async def expire(self, doc_id):
        """매일 종료(`rag_pipeline`)."""
        async with self.pipe.acquire() as conn:
            assert await expire_document(conn, doc_id, today_kst())

    async def last(self, doc_id):
        return await self.owner.fetchval(LAST, doc_id)

    async def access(self, doc_id):
        return tuple(await self.owner.fetchrow(ACCESS, doc_id))


@asynccontextmanager
async def _desk(tokenizer):
    async with isolated_db() as db, role_pool(db, "rag_app") as app_pool, role_pool(db, "rag_pipeline", max_size=2) as pipe:
        await _apply_pr6_increments(db.owner)
        await _seed_users(db.owner)
        async with http(_make_app(app_pool)) as client:
            desk = Desk(db.owner, client, pipe, _worker(pipe, tokenizer))
            desk.db, desk.app_pool = db, app_pool
            yield desk


def test_the_database_remembers_which_version_was_published_last(tokenizer):
    async def run():
        async with _desk(tokenizer) as desk:
            owner = desk.owner
            old, cur = await _doc(owner, "K-DOWN", B_HR, B_HR, B_HR)
            assert await desk.last("K-DOWN") == cur  # 게시될 때 적음
            await desk.down("K-DOWN")
            assert await desk.last("K-DOWN") == cur  # 급히 내리기(rag_app)

            _, cur = await _doc(owner, "K-EXPIRE", B_HR, B_HR, B_HR)
            await desk.end("K-EXPIRE", -1)
            await desk.expire("K-EXPIRE")
            assert await desk.last("K-EXPIRE") == cur  # 매일 종료(rag_pipeline)

            # 되돌려 번호가 작은 판이 현행이 된 뒤 내림, 같은 날 다른 판을 되살렸다가 또 내림. 종료일로는 가릴 수 없음
            old, cur = await _doc(owner, "K-BACK", B_HR, B_HR, B_HR)
            assert await desk.work(await _restore(desk.client, "rollback", "K-BACK", old, cur)) == ("done", None)
            await desk.down("K-BACK")
            assert await desk.last("K-BACK") == old
            assert await owner.fetchval("SELECT count(DISTINCT effective_to) FROM document_version WHERE doc_id = 'K-BACK'") == 1
            assert await desk.work(await desk.back("K-BACK", cur)) == ("done", None)
            await desk.down("K-BACK")
            assert await desk.last("K-BACK") == cur

            # 내려 둔 동안 열람 값을 바꿈
            for n, (now, steps, kept) in enumerate((
                    (B_HR_LGL, [B_HR], True), (B_HR_LGL, [A_HR], True), (ALL, [B_HR], True), (B_HR_LGL, [("B", ["LGL", "HR"])], True),
                    (A_HR, [B_HR], False), (B_HR, [B_HR_LGL], False), (B_HR, [ALL], False), (B_HR, [B_FIN], False),
                    (A_HR, [B_HR_LGL, A_HR], False), (B_HR, [B_FIN, B_HR], False), (B_HR_LGL, [B_HR, B_HR_LGL], False))):
                doc_id = f"K-WHILE-{n}"
                vid, = await _doc(owner, doc_id, now, now)
                await desk.down(doc_id)
                await desk.acl(doc_id, *steps)
                assert await desk.last(doc_id) == (vid if kept else None), (now, steps)
                # 종료일이 지났지만 아직 닫히지 않은 동안 바꾼 것도 같음. 종료일 당일까지는 게시 중
                for when, days, keeps in (("ENDED", -1, kept), ("TODAY", 0, True)):
                    vid, = await _doc(owner, f"{doc_id}-{when}", now, now)
                    await desk.end(f"{doc_id}-{when}", days)
                    await desk.acl(f"{doc_id}-{when}", *steps)
                    await (desk.expire if days else desk.down)(f"{doc_id}-{when}")
                    assert await desk.last(f"{doc_id}-{when}") == (vid if keeps else None), (when, now, steps)
            # 게시 중에 바꾼 것은 지우지 않음. 닫으면서 넓히는 한 문장은 비움
            vid, = await _doc(owner, "K-LIVE", A_HR, A_HR)
            await desk.acl("K-LIVE", B_HR_LGL)
            await desk.down("K-LIVE")
            assert await desk.last("K-LIVE") == vid
            await _doc(owner, "K-ONCE", A_HR, A_HR)
            await owner.execute("UPDATE document SET current_version_id = NULL, security_level = 'B' WHERE doc_id = 'K-ONCE'")
            assert await desk.last("K-ONCE") is None
            # 아무 계정도 직접 못 씀
            for role in ("rag_app", "rag_pipeline", "rag_batch"):
                async with role_pool(desk.db, role, max_size=1) as pool:
                    with pytest.raises(asyncpg.InsufficientPrivilegeError):
                        await pool.execute("UPDATE document SET last_published_version_id = NULL WHERE doc_id = 'K-LIVE'")
    asyncio.run(run())


def test_the_version_published_last_comes_back_with_the_present_access(tokenizer):
    async def run():
        async with _desk(tokenizer) as desk:
            owner = desk.owner
            no_grade = _head("R-NOGRADE", B_HR).replace("security_level: B", "security_level: null").replace("allowed_depts: [HR]", "allowed_depts: null")
            for doc_id, head, now, live, who in (
                    ("R-WIDER", B_HR, B_HR, [B_HR_LGL], "admin_hr"),     # 게시 중에 넓힘
                    ("R-LOWERED", A_HR, A_HR, [B_HR_LGL], "admin_hr"),   # 게시 중에 등급을 낮춤
                    ("R-MOVED", B_FIN, B_FIN, [B_HR], "admin_hr"),       # 게시 중에 부서를 옮김. 머리말과 겹치는 부서가 없음
                    ("R-NARROWER", ALL, ALL, [A_HR], "company_admin"),        # 게시 중에 좁힘
                    ("R-NOGRADE", no_grade, B_HR, [B_HR_LGL], "admin_hr")):  # 등급 · 부서를 읽을 수 없는 머리말
                vid, = await _doc(owner, doc_id, now, head)
                await desk.acl(doc_id, *live)
                want = await desk.access(doc_id)
                await desk.down(doc_id)
                r = await desk.back(doc_id, vid, who)
                assert r.status_code == 202 and r.json()["access_change"] is None, (doc_id, r.text)
                payload = json.loads(await owner.fetchval("SELECT restore_payload::text FROM pipeline_job WHERE doc_id = $1", doc_id))
                assert (payload["security_level"], payload["allowed_depts"], payload["is_discoverable"]) == want
                assert await desk.work(r) == ("done", None), doc_id
                assert await desk.access(doc_id) == want and want[:2] == (live[-1][0], live[-1][1])
                line, = await _audits(owner, "doc_reactivate", doc_id)
                assert (line["after"]["security_level"], line["after"]["allowed_depts"], line["after"]["is_discoverable"]) == want
            # 내려 둔 동안 좁히기만 함: 좁힌 값 그대로
            vid, = await _doc(owner, "R-DOWN", B_HR_LGL, ALL)
            await desk.down("R-DOWN")
            await desk.acl("R-DOWN", B_HR)
            r = await desk.back("R-DOWN", vid)
            assert r.json()["access_change"] is None and await desk.work(r) == ("done", None)
            assert await desk.access("R-DOWN") == ("B", ["HR"], False)
            # 더 옛 판, 그리고 되돌리기(한 번 게시됐던 판이어도)는 더 좁은 쪽
            old, cur = await _doc(owner, "R-OLDER", B_HR_LGL, A_HR, B_HR_LGL)
            await desk.down("R-OLDER")
            assert (await desk.back("R-OLDER", old, "admin")).status_code == 404
            assert await desk.work(await desk.back("R-OLDER", old)) == ("done", None)
            assert await desk.access("R-OLDER") == ("A", ["HR"], False)
            old, cur = await _doc(owner, "R-ROLLBACK", A_HR, A_HR, B_HR_LGL)
            await desk.publish("R-ROLLBACK", old)
            await desk.acl("R-ROLLBACK", B_HR_LGL)
            await owner.execute("UPDATE document_version SET version_status = 'archived' WHERE version_id = $1", cur)
            await desk.down("R-ROLLBACK")
            await desk.publish("R-ROLLBACK", cur)
            assert await desk.last("R-ROLLBACK") == cur
            assert await desk.work(await _restore(desk.client, "rollback", "R-ROLLBACK", old, cur)) == ("done", None)
            assert await desk.access("R-ROLLBACK") == ("A", ["HR"], False)
            # 머리말이 통째로 없거나 깨진 판, 퇴사자 폐기 판은 마지막 게시 판이어도 막음
            for n, head in enumerate(("", "---\ndoc_id: [\n---\n", _head("OTHER-1", B_HR))):
                vid, = await _doc(owner, f"R-BROKEN-{n}", B_HR, head)
                await desk.down(f"R-BROKEN-{n}")
                r = await desk.back(f"R-BROKEN-{n}", vid)
                assert (r.status_code, r.json()["error"]["detail"]) == (409, {"reason": "RESTORE_ACL_UNREADABLE"})
            vid, = await _doc(owner, "R-PURGED", B_HR, B_HR)
            await desk.down("R-PURGED")
            await owner.execute("UPDATE document_version SET pii_purged_at = now() WHERE version_id = $1", vid)
            assert (await desk.back("R-PURGED", vid)).json()["error"]["detail"] == {"reason": "PII_PURGED"}
    asyncio.run(run())


def test_access_widened_or_moved_while_closed_gets_the_same_checks_as_an_older_version(tokenizer):
    async def run():
        async with _desk(tokenizer) as desk:
            owner = desk.owner
            vid, = await _doc(owner, "W-LOWERED", A_HR, A_HR)
            await desk.down("W-LOWERED")
            await desk.acl("W-LOWERED", B_HR_LGL)
            assert (await desk.back("W-LOWERED", vid, "admin")).status_code == 404  # 기본값에서 COMMON ADMIN 은 HR·LGL B급 못 봄(12-31 사용자)
            await asyncio.sleep(0.2)
            assert [(a["via"], a["reason"]) for a in await _audits(owner, "acl_denied", "W-LOWERED")] == [("reactivate", "dept_forbidden")]
            assert (await desk.back("W-LOWERED", vid, "admin_hr")).status_code == 404  # 기본 HR ADMIN 도 A급 판은 못 봄
            r = await desk.back("W-LOWERED", vid, "company_admin")
            assert r.json()["access_change"]["after"] == {"security_level": "A", "allowed_depts": ["HR"], "is_discoverable": False}
            assert await desk.work(r) == ("done", None) and await desk.access("W-LOWERED") == ("A", ["HR"], False)

            vid, = await _doc(owner, "W-MOVED", B_FIN, B_FIN)
            await desk.down("W-MOVED")
            await desk.acl("W-MOVED", B_HR)
            error = (await desk.back("W-MOVED", vid)).json()["error"]
            assert error["detail"] == {"reason": "RESTORE_ACL_CONFLICT"} and "되돌려 놓고" in error["message"] and "다시 옮기면" in error["message"]
            await desk.acl("W-MOVED", B_FIN)  # 안내대로: 부서를 되돌려 놓고, 되살리고, 다시 옮김
            assert await desk.work(await desk.back("W-MOVED", vid)) == ("done", None)
            await desk.acl("W-MOVED", B_HR)
            assert await desk.access("W-MOVED") == ("B", ["HR"], False)

            no_grade = _head("W-NOGRADE", B_HR).replace("security_level: B", "security_level: null")
            vid, = await _doc(owner, "W-NOGRADE", B_HR, no_grade)
            await desk.down("W-NOGRADE")
            await desk.acl("W-NOGRADE", B_HR_LGL)
            assert (await desk.back("W-NOGRADE", vid)).json()["error"]["detail"] == {"reason": "RESTORE_ACL_UNREADABLE"}
    asyncio.run(run())


def test_the_worker_decides_again_from_the_locked_document(tokenizer):
    """접수와 처리 사이에 생긴 일. 열람 값과 현행(없음)은 접수 때와 같아 다른 검사로는 가릴 수 없는 경우들."""
    async def run():
        async with _desk(tokenizer) as desk:
            owner = desk.owner

            async def closed(doc_id):
                """A급 [HR] 판 둘. 마지막 판을 게시해 둔 채 B급 [HR, LGL] 로 낮추고 내림."""
                old, cur = await _doc(owner, doc_id, A_HR, A_HR, A_HR)
                await desk.acl(doc_id, B_HR_LGL)
                await desk.down(doc_id)
                return old, cur

            async def stops(doc_id, res):
                before = await desk.access(doc_id), await owner.fetchval("SELECT current_version_id FROM document WHERE doc_id = $1", doc_id)
                assert before == (("B", ["HR", "LGL"], False), None)
                assert await desk.work(res) == ("skipped", "SKIP:STATE_CHANGED"), doc_id
                assert (await desk.access(doc_id), await owner.fetchval("SELECT current_version_id FROM document WHERE doc_id = $1", doc_id)) == before

            # 다른 판이 게시됐다가 다시 내려감
            old, cur = await closed("T-OTHER")
            r = await desk.back("T-OTHER", cur)
            assert r.json()["access_change"] is None
            await desk.publish("T-OTHER", old)
            await desk.down("T-OTHER")
            await stops("T-OTHER", r)
            # 넓혔다가 도로 좁힘
            _, cur = await closed("T-WIDENED")
            r = await desk.back("T-WIDENED", cur)
            await desk.acl("T-WIDENED", ALL, B_HR_LGL)
            await stops("T-WIDENED", r)
            # 더 옛 판을 요청한 사이 그 판이 게시됐다가 내려감: 이제는 지금 값 그대로라 알린 값과 다름
            old, _ = await closed("T-OLDER")
            r = await desk.back("T-OLDER", old)
            assert r.json()["access_change"]["after"]["security_level"] == "A"
            await desk.publish("T-OLDER", old)
            await desk.down("T-OLDER")
            await stops("T-OLDER", r)
            # 다시 정한 값이 알린 값과 같으면 그대로 함
            old, cur = await _doc(owner, "T-SAME", B_HR, B_HR, B_HR)
            await desk.down("T-SAME")
            r = await desk.back("T-SAME", cur)
            await desk.publish("T-SAME", old)
            await desk.down("T-SAME")
            assert await desk.work(r) == ("done", None)
    asyncio.run(run())


def test_versions_published_in_other_ways_count_too(tokenizer):
    async def run():
        async with _desk(tokenizer) as desk:
            owner = desk.owner

            async def widened_then_reopened(doc_id, vid):
                await desk.acl(doc_id, B_HR_LGL)
                await desk.down(doc_id)
                assert await desk.last(doc_id) == vid
                assert await desk.work(await desk.back(doc_id, vid, "company_admin")) == ("done", None)
                assert await desk.access(doc_id) == ("B", ["HR", "LGL"], False)

            old, cur = await _doc(owner, "P-ROLLED", B_HR, B_HR, B_HR)  # 되돌려 현행이 된 판
            assert await desk.work(await _restore(desk.client, "rollback", "P-ROLLED", old, cur)) == ("done", None)
            await widened_then_reopened("P-ROLLED", old)

            await _insert_doc(owner, "P-APPROVED", "P-APPROVED", dept="HR", level="B", allowed=["HR"], review_needed=True, review_reason="low_confidence")
            vid = await _insert_ver(owner, "P-APPROVED", "v1.0", "pending_review", head=_head("P-APPROVED", B_HR), start=today_kst(), chunk_table="chunk_history")
            await owner.execute("UPDATE document_version SET sync_quarter = '2026-Q4' WHERE version_id = $1", vid)
            assert await desk.work(await desk.client.post(f"{DOCS}/P-APPROVED/versions/{vid}/approve", headers=_as("company_admin"))) == ("done", None)
            await widened_then_reopened("P-APPROVED", vid)

            await _insert_doc(owner, "P-PACK", "P-PACK", dept="HR", level="B", allowed=["HR"])  # 팩 설치 · 업로드가 현행을 정하는 함수
            vid = await _insert_ver(owner, "P-PACK", "v1.0", "active", head=_head("P-PACK", B_HR), chunk_table="chunk")
            async with desk.pipe.acquire() as conn:
                await point_to_version(conn, vid, split_header(_head("P-PACK", B_HR))[0], "2026-Q4")
            await widened_then_reopened("P-PACK", vid)
    asyncio.run(run())


def test_the_database_and_the_apps_agree_on_which_version_is_current(tokenizer):
    """트리거와 증분의 채우기가 보는 현행은 `current_predicate` 와 같음. 채우기는 고친 시각 · 용어 · 엣지를 건드리지 않고 다른 연결을 기다리게 함."""
    async def run():
        async with _desk(tokenizer) as desk:
            owner, today, docs = desk.owner, today_kst(), {}
            for status in ("active", "archived", "pending_review", "rejected"):
                for days in (None, -1, 0, 1):
                    doc_id = f"C-{status}-{days}"
                    docs[doc_id], = await _doc(owner, doc_id, A_HR, A_HR)
                    await owner.execute("UPDATE document_version SET version_status = $2, effective_to = $3 WHERE version_id = $1", docs[doc_id], status,
                                        None if days is None else today + timedelta(days=days))
            docs["C-NONE"], = await _doc(owner, "C-NONE", A_HR, A_HR)
            await owner.execute("UPDATE document SET current_version_id = NULL WHERE doc_id = 'C-NONE'")
            sql, args = render("SELECT d.doc_id FROM document d JOIN document_version v USING (doc_id) WHERE {current}", current=current_predicate(today))
            current = {r["doc_id"] for r in await owner.fetch(sql, *args)}
            assert current == {"C-active-None", "C-active-0", "C-active-1"}

            async def kept():
                return {doc_id for doc_id, vid in docs.items() if await desk.last(doc_id) == vid}
            assert await kept() == set(docs)
            await owner.execute("UPDATE document SET security_level = 'B'")
            assert await kept() == current

            await owner.execute(ROLLBACK.read_text(encoding="utf-8"))
            await owner.execute("CREATE OR REPLACE FUNCTION fn_sync_doc_acl_to_semantics() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE 'must not run'; END $$")
            times = "SELECT array_agg(updated_at ORDER BY doc_id) FROM document"
            before = await owner.fetchval(times)
            write = "SET lock_timeout = '200ms'; UPDATE document SET is_discoverable = false WHERE doc_id = 'C-NONE'; RESET lock_timeout"
            change = owner.transaction()
            await change.start()
            assert await apply_increment(owner, INCREMENT)
            with pytest.raises(asyncpg.LockNotAvailableError):
                await desk.app_pool.execute(write)
            await change.rollback()  # 도중에 실패하면 꺼 둔 트리거도 되살아남
            await desk.app_pool.execute(write)
            assert await owner.fetchval("SELECT updated_at > $1 FROM document WHERE doc_id = 'C-NONE'", max(before))
            before = await owner.fetchval(times)
            assert await apply_increment(owner, INCREMENT)
            assert await kept() == current and await owner.fetchval(times) == before
            await desk.app_pool.execute(write)
            assert await owner.fetchval(times) != before
    asyncio.run(run())


def test_documents_published_before_the_increment_are_filled_in(tokenizer):
    async def run():
        async with _desk(tokenizer) as desk:
            owner = desk.owner
            await owner.execute(ROLLBACK.read_text(encoding="utf-8"))
            vids = {doc_id: (await _doc(owner, doc_id, A_HR, A_HR))[0] for doc_id in ("F-OPEN", "F-ENDED", "F-CLOSED")}
            await desk.end("F-ENDED", -1)
            await desk.down("F-CLOSED")
            assert await apply_increment(owner, INCREMENT)
            assert [await desk.last(doc_id) for doc_id in vids] == [vids["F-OPEN"], None, None]
            await desk.expire("F-ENDED")
            await desk.acl("F-OPEN", B_HR_LGL)
            await desk.down("F-OPEN")
            r = await desk.back("F-OPEN", vids["F-OPEN"], "admin_hr")
            assert r.json()["access_change"] is None and await desk.work(r) == ("done", None)
            assert await desk.access("F-OPEN") == ("B", ["HR", "LGL"], False)
            assert await desk.last("F-ENDED") is None
    asyncio.run(run())


def test_document_management_works_before_the_increment(tokenizer):
    """칸 · 함수가 없는 DB: 문서 관리는 그대로 되고, 되살리기는 모두 더 좁은 쪽. 그 뒤 증분을 넣으면 그때 내려가 있던 문서도 더 좁은 쪽."""
    async def run():
        async with _desk(tokenizer) as desk:
            owner = desk.owner
            await owner.execute(ROLLBACK.read_text(encoding="utf-8"))
            assert not await owner.fetchval("SELECT count(*) FROM pg_attribute WHERE attrelid = 'public.document'::regclass AND attname = 'last_published_version_id'")
            same, = await _doc(owner, "O-SAME", B_HR, B_HR)
            wide, = await _doc(owner, "O-WIDE", B_HR, B_HR)
            await desk.acl("O-WIDE", B_HR_LGL)
            for doc_id in ("O-SAME", "O-WIDE"):
                assert (await desk.client.get(f"{DOCS}/{doc_id}", headers=_as("admin"))).status_code == 200
                await desk.down(doc_id)
            assert (await desk.client.get(DOCS, headers=_as("admin"))).status_code == 200
            assert await desk.work(await desk.back("O-SAME", same)) == ("done", None)
            assert (await desk.back("O-WIDE", wide)).status_code == 503
            assert await apply_increment(owner, INCREMENT)
            r = await desk.back("O-WIDE", wide)
            assert r.json()["access_change"]["after"]["allowed_depts"] == ["HR"] and await desk.work(r) == ("done", None)
    asyncio.run(run())


@pytest.mark.parametrize("ended", (False, True))
def test_a_grade_a_text_stays_closed_when_the_document_was_lowered_while_not_current(api, monkeypatch, tokenizer, ended):
    """A급 [HR] 문서를 내림(또는 종료일이 지났고 매일 종료가 아직 안 닫음) → 정리한 새 판을 준비하며 7.1 로 B급 [HR, LGL] → 새 판 대신 그 판을 되살림.
    앱 전체를 `rag_app` 으로 띄워 봄."""
    from rag_api import main
    install(monkeypatch)
    doc_id = "LEAK-1"

    async def run():
        async with isolated_db() as db, role_pool(db, "rag_pipeline", max_size=2) as pipe:
            owner = db.owner
            await _apply_pr6_increments(owner)
            await owner.execute("GRANT SELECT ON department, ontology_concept, chunk, chunk_history, document_version, document, law_reference, law_chunk,"
                                " knowledge_assertion, user_account TO rag_app")
            people = {**ACCOUNTS,
                      "admin_hr": ACCOUNTS["admin"]._replace(login_id="admin.hr", dept_code="HR", requested_dept_code="HR"),
                      "chief": ACCOUNTS["admin"]._replace(login_id="chief", dept_code="HR", requested_dept_code="HR", role="company_admin")}
            await owner.executemany(
                "INSERT INTO user_account (login_id, name, requested_dept_code, dept_code, extra_depts, role, status, approved_at)"
                " VALUES ($1, $2, $3, $4::varchar, $5, $6, $7, now())", [people[who] for who in ("admin", "admin_hr", "chief", "hr", "lgl")])
            vid, = await _doc(owner, doc_id, A_HR, A_HR)
            monkeypatch.setenv("DATABASE_URL", db.dsn("rag_app"))
            app = main.create_app()
            async with main.lifespan(app), httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                assert await app.state.pool.fetchval("SELECT session_user") == "rag_app"

                async def sees(who):
                    view = await client.get(f"/api/v1/documents/{doc_id}", headers=headers(who))
                    found = await client.post("/api/v1/search/documents", json={"query": SECRET, "limit": 30}, headers=headers(who))
                    answer = await client.post("/api/v1/qa/answers", json={"question": f"{SECRET} 알려줘"}, headers=headers(who))
                    assert (found.status_code, answer.status_code) == (200, 200), (found.text, answer.text)
                    return view.status_code, SECRET in view.text, doc_id in found.text, doc_id in answer.text

                async def admin(method, path, body, who="admin"):
                    return await client.request(method, f"{DOCS}/{doc_id}/{path}", json=body, headers=headers(who))

                nothing, everything = (404, False, False, False), (200, True, True, True)
                assert await sees("hr") == everything and await sees("lgl") == nothing
                if ended:
                    await owner.execute("UPDATE document_version SET effective_to = $2 WHERE version_id = $1", vid, today_kst() - timedelta(days=1))
                else:
                    assert (await admin("POST", "unpublish", {"reason": "정리"})).status_code == 200
                assert (await admin("PATCH", "acl", {"security_level": "B", "allowed_depts": ["HR", "LGL"], "reason": "정리한 새 판 준비"})).status_code == 200
                if ended:
                    async with pipe.acquire() as conn:
                        assert await expire_document(conn, doc_id, today_kst())
                body = {"version_id": str(vid), "effective_to": None}
                assert (await admin("POST", "reactivate", body)).status_code == 404
                assert (await admin("POST", "reactivate", body, "admin.hr")).status_code == 404  # 기본 HR ADMIN 도 A급 판은 못 봄
                r = await admin("POST", "reactivate", body, "chief")
                assert r.status_code == 202 and r.json()["access_change"]["after"]["security_level"] == "A"
                await one(_worker(pipe, tokenizer), pipe)
                assert await owner.fetchval("SELECT outcome FROM pipeline_job_result WHERE doc_lineage_key = $1", doc_id) == "done"
                assert await sees("lgl") == await sees("admin") == nothing and await sees("hr") == everything
    monkeypatch.setattr(main, "OpenAIEmbeddingClient", lambda *args: FakeEmbedder())
    monkeypatch.setattr(main, "_embeds_as_promised", lambda *args: True)  # 가짜 임베딩이라 모델은 확인하지 않음(test_embed_check.py)
    monkeypatch.setattr(main, "LLMClient", lambda cfg, *, approve=None: FakeLLM(cfg=cfg))
    asyncio.run(run())
