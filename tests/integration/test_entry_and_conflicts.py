"""문서가 들어오고 나가는 길(급여의 문 · 원본이 지워짐 · 이관)과 충돌 후보 · 충돌 쌍 · 거둔 관계가 함께일 때."""
import asyncio
from datetime import UTC, datetime

from integration_common import keep_process_dictionary  # noqa: F401 (저절로 도는 fixture)
from job_logs import job_logs
from knowledge_common import RELATIONS, world
from test_api_conflict_candidates import TEN, TWELVE, meal, on_upload
from test_batch_import import batch, in_folder, tokenizer
from test_jobs_knowledge import night, pending

from rag_pipeline.original_reconcile import reconcile_originals

__all__ = ["batch", "job_logs", "tokenizer"]
SCALE = "\n## 제4조 (급여)\n| 직급 | 연봉 |\n|---|---|\n| 과장 | 52,000,000원 |\n"
PAY = SCALE.replace("직급", "성명").replace("과장", "홍길동")
WAITING = "SELECT review_reason, (SELECT count(*) FROM review_task t WHERE t.task_type = 'doc_classify' AND t.status = 'pending' AND t.target_id = v.version_id::text) AS tasks FROM document d JOIN document_version v USING (doc_id) WHERE d.doc_id = $1 AND v.version_status = 'pending_review'"


def go(steps):
    async def run():
        async with world() as w:
            await steps(w)
    asyncio.run(run())


def test_pay_and_a_conflict_together_leave_one_task_each():
    async def steps(w):
        await on_upload(w, "hold")
        await w.publish("FIN-9", dept="FIN", body=TWELVE)
        await w.publish("HR-27", dept="HR", body=TEN + PAY)
        assert [tuple(r) for r in await w.owner.fetch(WAITING, "HR-27")] == [("manual_review", 1)] and len(await pending(w)) == 1
        await w.publish("CX-5", dept="CX", body=meal("8천 원"))  # 충돌만으로 기다리는 판도 까닭을 판에 적음
        assert "review_reason: manual_review" in await w.owner.fetchval("SELECT raw_markdown FROM document_version WHERE doc_id = 'CX-5' AND version_status = 'pending_review'")
        tasks = len(await pending(w))
        await on_upload(w, "notify")  # 급여만으로 기다리는 판도 후보를 만듦
        await w.publish("SLS-3", dept="SLS", body=meal("9천 원") + PAY)
        assert [tuple(r) for r in await w.owner.fetch(WAITING, "SLS-3")] == [("manual_review", 1)] and len(await pending(w)) > tasks
    go(steps)


async def _taken_down(w, doc_id) -> None:
    """저장소에서 원본이 지워지고 30분이 지나 워커가 내림."""
    async def cycle():
        await reconcile_originals(w.pipe, w.files, timeout_s=5, period_s=300)
    w.files.remove_version(doc_id, await w.owner.fetchval("SELECT i.object_version_id FROM document d JOIN document_version v ON v.version_id = d.current_version_id"
                                                         " JOIN document_intake i ON i.intake_id = v.source_intake_id WHERE d.doc_id = $1", doc_id))
    await cycle()
    await w.owner.execute("UPDATE pipeline_checkpoint SET metadata_json = jsonb_set(metadata_json, ARRAY['since', $1, '1'], to_jsonb(extract(epoch FROM now()) - 1860)) WHERE pipeline_name = 'original-reconcile'", doc_id)
    await cycle()
    await w.run()
    assert await w.owner.fetchval("SELECT current_version_id FROM document WHERE doc_id = $1", doc_id) is None


def test_a_document_whose_original_was_removed_keeps_what_people_decided():
    """후보는 답할 것이 없어 밤에 닫히고, 다시 올리면 등록한 쌍은 "다시 확인", 거둔 관계는 거둔 채로."""
    async def steps(w):
        await w.publish("HR-27", dept="HR", body=TWELVE, extra="step_next: [EXIT-1]\n")
        await w.publish("EXIT-1", dept="HR")
        await w.publish("FIN-9", dept="FIN", body=TEN)
        await w.publish("SLS-3", dept="SLS", body=meal("9천 원"))
        w.files.set_modified("SLS-3", w.files.stored[-1]["version_id"], datetime.now(UTC))  # 메모리 저장소의 시계는 지난 날이라, 그대로면 저장소가 뒤처진 것으로 봄
        pair = await w.register("HR-27", "FIN-9")
        [relation] = (await w.call("admin", "GET", RELATIONS, doc_id="HR-27", relation_type="precedes"))[1]["relations"]
        assert (await w.call("admin", "POST", f"{RELATIONS}/{relation['assertion_id']}/revoke", {"reason": "머리말이 틀림"}))[0] == 200
        kept = [("conflictsWith", "FIN-9", "approved", True), ("precedes", "EXIT-1", "revoked", False)]
        assert await w.rows("HR-27") == kept
        about = {r[0] for r in await w.owner.fetch("SELECT target_id FROM review_task WHERE status = 'pending' AND payload_json -> 'docs' ? 'HR-27'")}
        assert about

        await _taken_down(w, "HR-27")
        assert await night(w) == len(about) and not about & set(await pending(w))
        await w.publish("HR-27", body=meal("8천 원"))
        assert await w.rows("HR-27") == kept
        assert pair in await pending(w)
    go(steps)


@in_folder
def test_an_imported_document_is_compared_but_never_held_for_a_conflict(batch):
    """올린 사람이 볼 수 있는 범위를 모르므로 회사가 `hold` 를 골라도 후보만 만듦."""
    async def steps(b):
        await on_upload(b, "hold")
        rule = "# 배포와 코드 리뷰 {}\n\n## 제1조 (한도)\n배포 서버의 하루 사용 한도는 {} 로 한다.\n"
        b.put("개발/하나.md", rule.format("하나", "12,000원"))
        assert (await b.apply())["개발/하나.md"][0] == "게시"
        b.put("개발/둘.md", rule.format("둘", "10,000원"))
        assert (await b.apply(run=False))["개발/둘.md"][0] == "게시"
        assert await b.owner.fetchval("SELECT coalesce(restore_payload ->> 'uploader_view', '') FROM pipeline_job") == ""
        await b.c.work()
        assert [d["version_status"] for d in await b.documents()] == ["active", "active"]
        assert await b.owner.fetchval("SELECT count(*) FROM review_task WHERE target_type = 'version_pair' AND status = 'pending'") == 1
        # 보류한 문서의 후보는 추천한 부서가 아니라 보류한 부서의 할 일
        await b.owner.execute("UPDATE document SET security_level = 'C', allowed_depts = ARRAY['ALL_EMP']")
        b.put("개발/대외비/셋.md", rule.format("셋", "9,000원"))
        assert (await b.apply())["개발/대외비/셋.md"][0] == "보류"
        owners = await b.owner.fetch("SELECT target_dept_owner FROM review_task WHERE target_type = 'version_pair' ORDER BY created_at OFFSET 1")
        assert owners and {r[0] for r in owners} == {"COMMON"}
    batch(steps)
