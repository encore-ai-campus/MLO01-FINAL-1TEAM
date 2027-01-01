"""더는 답할 것이 없는 지식의 할 일을 밤마다 닫기(실제 계정과 진짜 워커)."""
import asyncio

from integration_common import keep_process_dictionary  # noqa: F401 (저절로 도는 fixture)
from knowledge_common import CONFLICTS, uid, world
from test_api_conflict_candidates import CANDIDATES, TEN, TWELVE, listed, meal

from rag_pipeline.jobs import Tally
from rag_pipeline.jobs.knowledge import knowledge_upkeep


async def night(w) -> int:
    tally = Tally()
    async with w.pipe.acquire() as conn:
        await knowledge_upkeep(conn, tally)
    return tally.done


async def pending(w) -> list[str]:
    return [target for kind in ("version_pair", "conflict_pair") for target, status, _ in await w.tasks(kind) if status == "pending"]


def test_only_what_nobody_can_answer_any_more_is_closed():
    async def run():
        async with world() as w:
            for n, (allowed, body) in enumerate([(("ALL_EMP",), TWELVE), (("ALL_EMP",), TWELVE), (("FIN", "HR"), TWELVE)]):
                await w.publish(f"F-{n}", dept="FIN", body=body.replace("평일", ["평일", "주말", "야간"][n]), allowed=allowed)
                await w.publish(f"H-{n}", dept="HR", body=TEN.replace("평일", ["평일", "주말", "야간"][n]), allowed=("HR",) if n == 2 else ("ALL_EMP",))
            opened = await w.tasks("version_pair")
            assert opened and await night(w) == 0 and len(await listed(w, "company_admin")) == len(opened)  # 답할 수 있는 것은 그대로
            before = set(await pending(w))
            await w.publish("H-0", body=meal("12,000원"))  # 적힌 판이 지난 판이 됨
            gone = {t for t in before if "H-0" in t or await w.owner.fetchval("SELECT payload_json::text LIKE '%H-0%' FROM review_task WHERE target_id = $1", t)}
            after_publish = set(await pending(w))
            assert gone and gone <= after_publish and await night(w) == len(gone) and set(await pending(w)) == after_publish - gone
            assert await w.owner.fetchval("SELECT count(*) FROM review_task WHERE status = 'revoked' AND decided_by IS NULL AND decided_at IS NOT NULL") == len(gone)

            async def about(doc):
                return {r["target_id"] for r in await w.owner.fetch("SELECT target_id FROM review_task WHERE status = 'pending' AND payload_json -> 'docs' ? $1", doc)}
            await w.access("F-2", "B", "FIN")  # 이제 함께 볼 수 있는 부서가 없음
            apart = {t for t in await about("F-2") & await about("H-2")}
            assert apart and await night(w) == len(apart) and not apart & set(await pending(w))
            await w.access("F-1", "A", "FIN")
            assert (left := await about("F-1")) and await night(w) == len(left) and not await about("F-1")
    asyncio.run(run())


def test_a_waiting_version_keeps_its_candidate_and_a_recheck_goes_with_its_pair():
    async def run():
        async with world() as w:
            await w.publish("FIN-9", dept="FIN", body=TWELVE)
            version = await w.publish("HR-27", dept="HR", body=TEN, review=True, uploader="hr")
            assert await night(w) == 0 and len(await pending(w)) == 1
            status, _ = await w.call("admin", "POST", f"/admin/v1/documents/HR-27/versions/{version}/reject", {"reason": "다시 씀"})
            assert status == 200 and await night(w) == 1
            await w.publish("HR-27", body=meal("1만 1천 원"))
            pair = await w.register("FIN-9", "HR-27")
            assert await listed(w) == []
            await w.publish("HR-27", body=meal("9천 원"))
            assert await pending(w) == [pair] and await night(w) == 0
            # 화면의 거두기는 할 일도 닫으므로, 그 밖의 길로 거둔 쌍의 것이 남은 때
            await w.owner.execute("UPDATE knowledge_assertion SET status = 'revoked', is_active = FALSE, approved_by = $1 WHERE relation_type = 'conflictsWith'", uid("admin"))
            assert await night(w) == 1 and await pending(w) == []
            assert (await w.call("admin", "GET", CONFLICTS))[1]["conflicts"] == [] and (await w.call("admin", "GET", CANDIDATES))[0] == 200
    asyncio.run(run())
