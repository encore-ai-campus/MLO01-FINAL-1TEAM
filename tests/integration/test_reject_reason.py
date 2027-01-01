"""올린 사람의 진행 상태에 반려 사유(협업안내 v2.4 1.1). 반려한 사람과 시각은 관리자 · 부서 관리자의 문서 관리 화면에만(22차 3-1).
사유는 이벤트 로그의 그 판 `doc_reject` 줄을 실제 `rag_pipeline` 권한으로 읽음."""
import asyncio
import json

import pytest
from fakes import real_tokenizer_path
from formats_common import FIN, UPLOAD, site
from test_api_documents_admin import _as, _ctx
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
        assert (shown["status"], shown["reject_reason"]) == ("rejected", "기한이 틀림. 담당 ●●●-●●●●-●●●●")  # 판마다 제 사유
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


MOVED = "UPDATE user_account SET dept_code = 'HR' WHERE user_id = $1"


@pytest.mark.parametrize("change", ["moved", "raised", "closed", "both_moved"])
def test_the_reason_goes_away_when_the_document_can_no_longer_be_seen(on_site, change):
    """22차 3-1 · 검토 6 P1: 사유는 현재 문서와 반려 판 머리말을 둘 다 볼 수 있을 때만. 나머지 상태는 그대로 보임."""
    async def go(s):
        job = await s.accepted("a.md", MD.format(1).encode(), doc_id="IT-FIN-985", security_level="A" if change == "moved" else "B")
        await s.run()
        version = (await s.status(job["job_id"]))["version_id"]
        s.contexts["boss"] = _ctx(FIN, "COMPANY_ADMIN", "FIN")
        res = await s.call("POST", f"/IT-FIN-985/versions/{version}/reject", "boss", json={"reason": "지급표가 빠짐"})
        assert res.status_code == 200, res.text
        before = await s.status(job["job_id"])
        assert (before["status"], before["reject_reason"]) == ("rejected", "지급표가 빠짐")
        if change in ("moved", "both_moved"):  # 올린 사람이 인사로 옮김
            s.contexts["fin"] = _ctx(FIN, "DEPT_MANAGER", "HR")
            await s.owner.execute(MOVED, FIN)
        if change in ("raised", "closed", "both_moved"):  # 문서가 인사의 A급이 되거나 열람 부서가 HR 로 바뀜(판 머리말은 FIN 유지)
            await s.owner.execute("UPDATE document SET security_level = $1, allowed_depts = '{HR}' WHERE doc_id = 'IT-FIN-985'",
                                  "A" if change == "raised" else "B")
        after = await s.status(job["job_id"])
        assert after == before | {"reject_reason": None}
        async with s.uploads.stream("GET", f"{UPLOAD}/{job['job_id']}/events", headers=_as("fin")) as stream:
            assert "지급표" not in "".join([line async for line in stream.aiter_lines()])
    on_site(go)


def test_the_first_version_of_a_new_document_shows_its_reason(on_site):
    """처음 올린 문서는 게시된 적이 없어도 문서 행이 접수 때의 열람 값을 가짐."""
    async def go(s):
        job = await s.accepted("a.md", MD.format(1).encode(), doc_id="IT-FIN-985")
        await s.run()
        await reject(s, (await s.status(job["job_id"]))["version_id"], "다시 써 주세요")
        row = await s.owner.fetchrow("SELECT current_version_id, allowed_depts FROM document WHERE doc_id = 'IT-FIN-985'")
        assert tuple(row) == (None, ["FIN"])
        assert (await s.status(job["job_id"]))["reject_reason"] == "다시 써 주세요"
    on_site(go)


def test_a_version_pushed_out_by_a_newer_one_has_no_reason(on_site):
    async def go(s):
        job = await s.accepted("a.md", MD.format(1).encode(), doc_id="IT-FIN-985")
        await s.run()
        await s.owner.execute("UPDATE document_version SET version_status = 'rejected' WHERE doc_id = 'IT-FIN-985'")
        shown = await s.status(job["job_id"])
        assert (shown["status"], shown["reject_reason"]) == ("rejected", None)
    on_site(go)
