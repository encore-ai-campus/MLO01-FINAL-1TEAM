"""올린 사람의 진행 상태에 반려 사유(협업안내 v2.4 1.1). 반려한 사람과 시각은 관리자 · 부서 관리자의 문서 관리 화면에만(22차 3-1).
사유는 이벤트 로그의 그 판 `doc_reject` 줄을 실제 `rag_pipeline` 권한으로 읽음."""
import asyncio
import json

import pytest
from fakes import real_tokenizer_path
from formats_common import UPLOAD, site
from test_api_documents_admin import _as
from test_ingest_reservation_recovery import rustfs

from rag_shared.embed_tokens import load_tokenizer

FORM = {"mode": "new_version", "doc_id": "IT-FIN-985", "effective_from": "2026-12-01"}
MD = "## 제1조\n글 {}.\n"


@pytest.fixture(scope="module")
def on_site():
    tokenizer = load_tokenizer(real_tokenizer_path())

    def run(fn):
        async def go(s3, raw):
            async with site(s3, raw, tokenizer) as s:
                await fn(s)
        with rustfs() as (s3, raw):
            asyncio.run(go(s3, raw))
    return run


async def reject(s, version_id, reason):
    res = await s.call("POST", f"/IT-FIN-985/versions/{version_id}/reject", json={"reason": reason})
    assert res.status_code == 200, res.text


def test_the_uploader_sees_why_each_version_was_rejected(on_site):
    async def go(s):
        assert await s.pipe_pool.fetchval("SELECT session_user = 'rag_pipeline' AND current_user = 'rag_pipeline'")
        first = await s.accepted("a.md", MD.format(1).encode(), doc_id="IT-FIN-985")
        await s.run()
        waiting = await s.status(first["job_id"])
        assert (waiting["status"], waiting["reject_reason"]) == ("pending_review", None)
        await reject(s, waiting["version_id"], "기한이 틀림. 담당 010-1234-5678")
        res = await s.upload("a.md", MD.format(2).encode(), **FORM)
        assert res.status_code == 202, res.text
        await s.run()
        second = res.json()
        await reject(s, (await s.status(second["job_id"]))["version_id"], "둘째도 틀림")

        shown = await s.status(first["job_id"])
        assert (shown["status"], shown["reject_reason"]) == ("rejected", "기한이 틀림. 담당 [연락처]")  # 판마다 제 사유
        assert (await s.status(second["job_id"]))["reject_reason"] == "둘째도 틀림"
        text = json.dumps(shown, ensure_ascii=False)
        assert shown.keys() == waiting.keys() and "rejected_by" not in text and "rejected_at" not in text
        async with s.uploads.stream("GET", f"{UPLOAD}/{first['job_id']}/events", headers=_as("fin")) as stream:
            events = [json.loads(line.removeprefix("data: ")) async for line in stream.aiter_lines() if line.startswith("data: ")]
        assert events == [shown]
        assert (await s.uploads.get(f"{UPLOAD}/{first['job_id']}", headers=_as("hr"))).status_code == 404
        # 남이 올린 작업을 보는 시스템 관리자에게는 비움: 소속 밖 A급의 사유가 여기로 새지 않게. 사유는 문서 관리 화면의 권한으로 봄
        assert (await s.status(first["job_id"], "admin"))["reject_reason"] is None
    on_site(go)


def test_a_version_pushed_out_by_a_newer_one_has_no_reason(on_site):
    async def go(s):
        job = await s.accepted("a.md", MD.format(1).encode(), doc_id="IT-FIN-985")
        await s.run()
        await s.owner.execute("UPDATE document_version SET version_status = 'rejected' WHERE doc_id = 'IT-FIN-985'")
        shown = await s.status(job["job_id"])
        assert (shown["status"], shown["reject_reason"]) == ("rejected", None)
    on_site(go)
