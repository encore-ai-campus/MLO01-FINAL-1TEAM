"""밖에서 지워진 원본의 문서를 내리기(16차 168 · 172줄)를 실제 저장소(S3 · 폴더)와 `rag_pipeline` 계정으로 끝까지: 대조 → 접수 → 워커."""
import asyncio
import json
import logging
import os
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from fakes import real_tokenizer_path
from formats_common import FORM, Site, site
from job_logs import job_logs
from storage_fakes import prepare_folder
from test_ingest_reservation_recovery import rustfs
from test_pipeline_worker import CountingEmbedder

from rag_pipeline import original_reconcile, worker
from rag_pipeline.offboarding import accounts
from rag_pipeline.original_reconcile import reconcile_originals
from rag_pipeline.server_check import JobServers
from rag_pipeline.storage import OriginalStore, S3Storage, StorageError, StorageTransientError
from rag_pipeline.storage.folder import FolderStorage
from rag_pipeline.store_gone import recent_missing
from rag_pipeline.store_move import check_recent_originals
from rag_pipeline.worker_metrics import read_counts
from rag_shared.current_version import today_kst
from rag_shared.embed_tokens import load_tokenizer

__all__ = ["job_logs"]
PERIOD = 300.0
UNDO = Path(__file__).parents[2] / "infra/database/proposals/v2.4/document-entry.rollback.sql"


@dataclass
class Company:
    s: Site
    store: OriginalStore
    root: Path | None  # 폴더 저장소의 자리. S3 면 None
    servers: JobServers = field(default_factory=JobServers)

    @property
    def owner(self):
        return self.s.owner

    # --- 문서 ----------------------------------------------------------------------------------------------
    async def publish(self, text: str, doc_id: str | None = None, *, run=True, actor="company_admin", **form) -> tuple[str, str]:
        """(문서, 작업)."""
        chosen = {"mode": "new_version", "doc_id": doc_id, "effective_from": FORM["effective_from"]} if doc_id else FORM
        res = await self.s.upload("글.md", f"## 제1조 (목적)\n{text}\n".encode(), actor, **(chosen | form))
        assert res.status_code == 202, res.text
        if run:
            await self.work()
        return res.json()["doc_id"], res.json()["job_id"]

    async def some(self, count: int, **form) -> list[str]:
        return [(await self.publish(f"규정 {n} 이다.", **form))[0] for n in range(count)]

    async def work(self) -> int:
        w = worker.Worker(self.s.pipe_pool, self.store, CountingEmbedder(), self.s.tokenizer, servers=self.servers)
        done = 0
        async with self.s.pipe_pool.acquire() as conn:
            while await w.run_once(conn):
                done += 1
        return done

    async def restart(self) -> None:
        await check_recent_originals(self.s.pipe_pool, self.store, timeout_s=5)

    async def state(self, doc_id: str):
        """(현행 판의 상태, 검색되는 청크 수)."""
        return tuple(await self.owner.fetchrow(
            "SELECT (SELECT version_status FROM document_version WHERE version_id = d.current_version_id) AS status,"
            " (SELECT count(*) FROM chunk c WHERE c.doc_id = d.doc_id) > 0 AS searched FROM document d WHERE doc_id = $1", doc_id))

    async def reactivate(self, doc_id: str) -> None:
        version_id = await self.owner.fetchval("SELECT version_id FROM document_version WHERE doc_id = $1 AND version_status = 'archived'"
                                               " ORDER BY created_at DESC LIMIT 1", doc_id)
        res = await self.s.call("POST", f"/{doc_id}/reactivate", "admin", json={"version_id": str(version_id), "effective_to": None})
        assert res.status_code == 202, res.text
        await self.work()
        assert await self.state(doc_id) == UP

    # --- 저장소에서 직접 ------------------------------------------------------------------------------------
    def folder(self, doc_id: str) -> Path:
        return self.root / doc_id

    def remove(self, doc_id: str) -> None:
        """관리자가 저장소에서 지움: 폴더는 통째로, S3 는 보통 삭제(표시가 얹힘)."""
        if self.root:
            self.folder(doc_id).rename(self.root.parent / f"bin-{doc_id}")
        else:
            self.s.s3.delete_object(Bucket=self.s.raw, Key=f"{doc_id}.md")

    def bring_back(self, doc_id: str) -> None:
        if self.root:
            (self.root.parent / f"bin-{doc_id}").rename(self.folder(doc_id))
            return
        for marker in self.s.s3.list_object_versions(Bucket=self.s.raw, Prefix=doc_id).get("DeleteMarkers", ()):
            self.s.s3.delete_object(Bucket=self.s.raw, Key=marker["Key"], VersionId=marker["VersionId"])

    def leave(self, name: str, *, minutes_ago: float = 60) -> None:
        """업로드 화면을 지나지 않고 저장소에 바로 놓은 원본."""
        (self.root / name).mkdir(exist_ok=True)
        path = self.root / name / f"{uuid4()}.md"
        path.write_text("# x\n", encoding="utf-8")
        os.utime(path, (path.stat().st_mtime - minutes_ago * 60,) * 2)

    # --- 대조 ----------------------------------------------------------------------------------------------
    async def cycle(self, store: OriginalStore | None = None) -> dict:
        """한 바퀴 돌고 적어 둔 것."""
        await reconcile_originals(self.s.pipe_pool, store or self.store, timeout_s=5, period_s=PERIOD)
        return json.loads(await self.owner.fetchval("SELECT metadata_json::text FROM pipeline_checkpoint WHERE pipeline_name = 'original-reconcile'"))

    async def minutes_pass(self, minutes: float) -> None:
        """앞의 관찰이 그만큼 오래된 것으로."""
        memory = json.loads(await self.owner.fetchval("SELECT metadata_json::text FROM pipeline_checkpoint WHERE pipeline_name = 'original-reconcile'"))
        memory["since"] = {doc_id: [version, first - minutes * 60, last - minutes * 60] for doc_id, (version, first, last) in memory["since"].items()}
        await self.owner.execute("UPDATE pipeline_checkpoint SET metadata_json = $1::jsonb WHERE pipeline_name = 'original-reconcile'", json.dumps(memory))

    async def wait_out(self, store: OriginalStore | None = None) -> dict:
        """흔적이 없어도 내릴 수 있을 만큼(기본 30분) 10분마다 돎."""
        for _ in range(3):
            await self.cycle(store)
            await self.minutes_pass(10)
        return await self.cycle(store)

    async def waiting(self) -> int:
        return await self.owner.fetchval("SELECT count(*) FROM pipeline_job WHERE job_type = 'delete'")

    async def receipts(self) -> int:
        return await self.owner.fetchval("SELECT count(*) FROM document_intake")

    async def audits(self) -> list:
        rows = await self.owner.fetch("SELECT actor_user_id, detail_json::text AS detail FROM auth_audit_log WHERE action = 'doc_unpublish' ORDER BY created_at")
        return [(r["actor_user_id"], json.loads(r["detail"])) for r in rows]

    async def setting(self, **changes) -> None:
        value = {"close_removed": True, "confirm_minutes": 30, "max_removed": 5} | changes
        await self.owner.execute("INSERT INTO system_setting (setting_key, setting_value) VALUES ('original_reconcile', $1::jsonb)"
                                 " ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value", json.dumps(value))


UP, DOWN = ("active", True), (None, False)


@pytest.fixture(scope="module")
def tokenizer():
    return load_tokenizer(real_tokenizer_path())


def _run(fn, tokenizer, root: Path | None) -> None:
    async def go(s3, raw):
        async with site(s3, raw, tokenizer) as s:
            storage: Any = FolderStorage(prepare_folder(root, "original"), "original", versioned=True) if root else S3Storage(s3, raw)
            company = Company(s, OriginalStore(storage), root)
            s.apps[0].state.original_store = company.store
            await fn(company)
            assert await s.advisory_locks() == 0
    with rustfs() as fixture:
        asyncio.run(go(*fixture))


@pytest.fixture(params=["folder", "s3"])
def on_both(request, tokenizer, tmp_path):
    return lambda fn: _run(fn, tokenizer, tmp_path / "original" if request.param == "folder" else None)


@pytest.fixture
def on_folder(tokenizer, tmp_path):
    return lambda fn: _run(fn, tokenizer, tmp_path / "original")


@pytest.fixture
def on_s3(tokenizer):
    return lambda fn: _run(fn, tokenizer, None)


def test_a_document_of_two_versions_goes_down_and_can_be_written_again(on_both):
    """한 판짜리로는 안 보이는 것: 남은 옛 판의 접수 때문에 다음 업로드가 버려지고 워커가 다시 뜨지 않음."""
    async def go(c):
        doc_id, *others = await c.some(3)
        await c.publish("고친 규정이다.", doc_id, effective_to=(today_kst() + timedelta(days=90)).isoformat())
        others += await c.some(1)
        await c.owner.execute("INSERT INTO review_task (task_type, target_type, target_id, target_dept_owner, status) VALUES ('quarterly_overdue', 'document', $1, 'FIN', 'pending')", doc_id)
        await c.setting(max_removed=1)
        c.remove(doc_id)
        before = await c.receipts()
        await (c.wait_out() if c.root else c.cycle())
        assert await c.waiting() == 1 and await c.receipts() == before + 1 and await c.state(doc_id) == UP  # 아직 접수만
        assert (await c.cycle())["held"] == 0  # 내리는 중인 것을 없는 것과 겹쳐 세지 않음
        assert await c.waiting() == 1 and await c.receipts() == before + 1
        assert await c.work() == 1

        assert await c.state(doc_id) == DOWN and [await c.state(other) for other in others] == [UP] * 3
        v = await c.owner.fetchrow("SELECT version_status, effective_to, raw_markdown FROM document_version WHERE doc_id = $1 AND doc_version = 'v1.1'", doc_id)
        assert (v["version_status"], v["effective_to"]) == ("archived", today_kst()) and "고친 규정" in v["raw_markdown"]
        (actor, detail), = await c.audits()
        assert actor is None and (detail["trigger"], detail["doc_id"], detail["marker"], detail["originals_gone"]) == ("original_removed", doc_id, c.root is None, 2 if c.root else 0)
        assert detail["before"] == {"effective_to": (today_kst() + timedelta(days=90)).isoformat()} and detail["trace_id"].startswith("reconcile-")
        assert await c.owner.fetchval("SELECT count(*) FROM review_task WHERE target_id = $1 AND status = 'pending'", doc_id) == 0
        gone = await c.owner.fetch("SELECT original_gone_at IS NOT NULL AS gone FROM document_intake WHERE doc_lineage_key = $1 AND kind = 'ingest'", doc_id)
        assert [r["gone"] for r in gone] == [c.root is not None] * 2  # 표시가 덮은 판은 저장소에 아직 있음

        await c.restart()
        assert (await c.wait_out())["held"] == 0 and await c.waiting() == 0 and len(await c.audits()) == 1  # 같은 지움으로 두 번 내리지 않음
        _, job_id = await c.publish("다시 쓴 규정이다.", doc_id)
        row = await c.s.result(job_id)
        assert (row["outcome"], row["result_code"]) == ("done", None) and await c.state(doc_id) == UP
    on_both(go)


def test_brought_back_by_an_administrator_it_stays_up_until_it_is_removed_again(on_both):
    async def go(c):
        doc_id, *_ = await c.some(3)
        c.remove(doc_id)
        await c.wait_out()
        await c.work()
        await c.reactivate(doc_id)
        await c.wait_out()
        assert await c.work() == 0 and await c.state(doc_id) == UP  # 원본은 아직 없음: 관리자가 정한 것을 뒤집지 않음
        c.bring_back(doc_id)
        await c.cycle()  # 다시 있는 원본: 없다는 표시를 지움. 사람이 한 일이 아니라 감사는 없음
        assert await c.owner.fetchval("SELECT count(*) FROM document_intake WHERE original_gone_at IS NOT NULL") == 0
        assert await c.owner.fetchval("SELECT count(*) FROM auth_audit_log WHERE action = 'original_mark'") == 0
        c.remove(doc_id)
        await c.wait_out()
        assert await c.work() == 1 and await c.state(doc_id) == DOWN and len(await c.audits()) == 2
    on_both(go)


def test_a_version_covered_by_a_marker_may_be_erased_after_the_document_is_brought_back(on_s3):
    """버킷의 규칙이 표시 밑에 남은 판을 나중에 마저 지움. 다시 살린 문서는 관리자가 정한 대로 둠."""
    async def go(c):
        doc_id, *_ = await c.some(3)
        c.remove(doc_id)
        await c.cycle()
        await c.work()
        await c.reactivate(doc_id)
        found = c.s.s3.list_object_versions(Bucket=c.s.raw, Prefix=doc_id)
        for old in (*found["Versions"], *found["DeleteMarkers"]):
            c.s.s3.delete_object(Bucket=c.s.raw, Key=old["Key"], VersionId=old["VersionId"])
        assert (await c.wait_out())["held"] == 0
        assert await c.work() == 0 and await c.state(doc_id) == UP and len(await c.audits()) == 1
    on_s3(go)


def test_a_store_older_than_the_database_takes_nothing_down(on_folder):
    """옛 백업이 붙음: 백업 뒤에 올린 문서가 없는 것은 지운 것이 아님. 다른 문서가 올라오면 지운 것으로 셈."""
    async def go(c):
        *old, late = await c.some(4)
        c.remove(late)
        assert (await c.wait_out())["held"] == 1 and await c.waiting() == 0
        await c.publish("그 뒤에 올린 규정이다.")
        assert (await c.wait_out())["held"] == 0
        assert await c.work() == 1 and await c.state(late) == DOWN and [await c.state(doc_id) for doc_id in old] == [UP] * 3
    on_folder(go)


def test_one_returned_original_that_is_not_the_same_does_not_stop_the_others(on_folder, caplog):
    async def go(c):
        wrong, right, *_ = sorted(await c.some(5))
        c.remove(wrong)
        c.remove(right)
        await c.wait_out()
        await c.work()
        c.bring_back(wrong)
        c.bring_back(right)
        for path in c.folder(wrong).iterdir():
            path.chmod(0o600)
            path.write_text("다른 글", encoding="utf-8")
        await c.cycle()
        marked = await c.owner.fetch("SELECT doc_lineage_key FROM document_intake WHERE original_gone_at IS NOT NULL")
        assert [r[0] for r in marked] == [wrong]
    with caplog.at_level(logging.WARNING, logger=original_reconcile.log.name):
        on_folder(go)
    assert [r.event for r in caplog.records if r.event.startswith("original.return")] == ["original.return_failed", "original.returned"]


def test_an_original_back_before_the_worker_looks_stays_up(on_both):
    async def go(c):
        doc_id, *_ = await c.some(3)
        c.remove(doc_id)
        await c.wait_out()
        c.bring_back(doc_id)
        assert await c.work() == 1 and await c.state(doc_id) == UP and await c.audits() == []
        assert await c.owner.fetchval("SELECT result_code FROM pipeline_job_result WHERE job_type = 'delete'") == "SKIP:STATE_CHANGED"
    on_both(go)


def test_the_wrong_place_takes_nothing_down_and_takes_nothing_in(on_folder, tmp_path, caplog):
    """빈 폴더가 붙음 · 다른 회사의 폴더(번호가 같은 문서도 있음) · 마운트가 풀림. 데이터 팩의 문서가 아무리 많아도 견준 문서로 세지 않음."""
    async def go(c):
        docs = await c.some(3)
        await c.owner.execute("INSERT INTO document (doc_id, title, doc_type, dept_owner, security_level, allowed_depts)"
                              " SELECT 'STD-HR-' || n, '표준 ' || n, 'standard_template', 'HR', 'D', ARRAY['PUBLIC'] FROM generate_series(100, 399) n")
        await c.owner.execute("INSERT INTO document_version (version_id, doc_id, doc_version, version_status, raw_markdown, content_hash, effective_from)"
                              " SELECT gen_random_uuid(), doc_id, 'v1.0', 'active', 'x', doc_id, '2026-01-01' FROM document WHERE doc_type = 'standard_template'")
        await c.owner.execute("UPDATE document d SET current_version_id = v.version_id FROM document_version v WHERE v.doc_id = d.doc_id AND d.doc_type = 'standard_template'")
        await c.setting(max_removed=1000)
        before = await c.receipts()
        elsewhere = {}
        for name in ("empty", "theirs"):
            elsewhere[name] = OriginalStore(FolderStorage(prepare_folder(tmp_path / name, "original"), "original", versioned=True))
        theirs = Company(c.s, elsewhere["theirs"], tmp_path / "theirs")
        for name in (*docs, "IT-HR-001", "IT-HR-002"):
            theirs.leave(name)
        seen = await c.wait_out(elsewhere["empty"])
        assert (seen["held"], seen["unregistered"]) == (3, 0) and (await read_counts(c.s.pipe_pool, stale_minutes=10, period_s=PERIOD))["originals_held"] == 3
        assert (await read_counts(c.s.pipe_pool, stale_minutes=10, period_s=PERIOD))["originals_unknown"] == 0
        await c.owner.execute("DELETE FROM pipeline_checkpoint WHERE pipeline_name = 'original-reconcile'")
        seen = await c.wait_out(elsewhere["theirs"])
        assert (seen["held"], seen["unregistered"]) == (3, 5)
        assert (await read_counts(c.s.pipe_pool, stale_minutes=10, period_s=PERIOD))["originals_unknown"] == 5
        assert await c.waiting() == 0 and await c.receipts() == before and [await c.state(doc_id) for doc_id in docs] == [UP] * 3
        (tmp_path / "empty" / ".rag-store").unlink()
        with pytest.raises(StorageError):
            await c.cycle(elsewhere["empty"])
        assert (await c.cycle())["held"] == 0  # 제자리로 돌아오면 아무 일도 없었음
    with caplog.at_level(logging.WARNING, logger=original_reconcile.log.name):
        on_folder(go)
    told = [r.getMessage() for r in caplog.records]
    assert [sum(text in m for m in told) for text in ("3개를 내리지 않고", "접수되지 않은 원본 5개")] == [2, 1]  # 수가 바뀐 주기에만
    assert not any("IT-" in m or "STD-" in m for m in told)  # 운영 로그에 문서 번호 없음


def test_the_command_lists_what_the_cycle_only_counts(on_folder, monkeypatch, capsys, job_logs):
    async def go(c):
        docs, before = await c.some(3), await c.receipts()
        c.leave("IT-FIN-900")
        c.remove(docs[1])
        dsn = c.s.pipe_pool._connect_args[0]
        monkeypatch.setenv("DATABASE_URL", dsn)
        monkeypatch.setenv("ORIGINAL_STORE", c.store.storage.url)
        assert await original_reconcile.main() == 0
        out = capsys.readouterr().out
        assert f"{docs[1]} " in out and "흔적 없이 없음, 정한 시간이 될 때까지 기다림" in out and "접수되지 않은 원본: IT-FIN-900.md" in out
        assert await c.receipts() == before and await c.waiting() == 0 and await c.owner.fetchval("SELECT count(*) FROM pipeline_checkpoint WHERE pipeline_name = 'original-reconcile'") == 0
        await c.setting(close_removed=False)
        await c.wait_out()
        for closing, told in ((False, "close_removed 가 꺼져 있어"), (True, "max_removed 를 올립니다")):
            await c.setting(close_removed=closing)
            if closing:
                c.remove(docs[0])  # 견준 문서의 절반 이상
            assert await original_reconcile.main() == 0 and told in capsys.readouterr().out

        def slow(*_, **__):
            raise TimeoutError
        monkeypatch.setattr(original_reconcile, "survey", slow)
        assert await original_reconcile.main() == 1 and "견주지 못함: TimeoutError" in capsys.readouterr().err
    on_folder(go)


def test_an_original_put_straight_into_the_store_is_only_counted(on_folder):
    """접수하지 않음(D8). 방금 놓은 것은 올리는 중일 수 있어 세지 않음."""
    async def go(c):
        docs, before = await c.some(3), await c.receipts()
        assert (await c.cycle())["unregistered"] == 0
        c.leave("IT-FIN-900")
        c.leave("IT-FIN-901", minutes_ago=1)
        assert (await c.cycle())["unregistered"] == 1
        for path in c.folder(docs[0]).iterdir():  # 접수한 판보다 새로 놓은 판이 있는 문서
            os.utime(path, (path.stat().st_mtime - 7200,) * 2)
        c.leave(docs[0])
        assert (await c.cycle())["unregistered"] == 2 and await c.receipts() == before
        # 저장은 됐고 접수를 확정하기 전인 것은 예약 대조의 몫
        await c.owner.execute("INSERT INTO pipeline_job (job_type, job_status, doc_lineage_key) VALUES ('ingest', 'reserved', 'IT-FIN-900')")
        assert (await c.cycle())["unregistered"] == 1
    on_folder(go)


def test_a_draft_waiting_for_review_goes_only_with_its_own_original(on_folder):
    async def go(c):
        kept, dropped, *_ = await c.some(5, doc_type="ojt_guide")  # 직원이 올리면 검수를 기다리는 종류
        for doc_id in (kept, dropped):
            await c.publish("검수를 기다리는 글이다.", doc_id, actor="emp")
            assert await c.owner.fetchval("SELECT count(*) FROM document_version WHERE doc_id = $1 AND version_status = 'pending_review'", doc_id) == 1
        current = await c.owner.fetchval("SELECT i.object_version_id FROM document d JOIN document_version v ON v.version_id = d.current_version_id"
                                         " JOIN document_intake i ON i.intake_id = v.source_intake_id WHERE d.doc_id = $1", kept)
        [path] = [p for p in c.folder(kept).iterdir() if current in p.name]
        path.unlink()
        c.remove(dropped)
        await c.wait_out()
        assert await c.work() == 2
        rows = await c.owner.fetch("SELECT doc_id, version_status, (SELECT count(*) FROM review_task t WHERE t.target_id = v.version_id::text AND t.status = 'pending') AS tasks"
                                   " FROM document_version v WHERE doc_id = ANY($1) AND doc_version = 'v1.1' ORDER BY doc_id = $2 DESC", [kept, dropped], kept)
        assert [tuple(r)[1:] for r in rows] == [("pending_review", 1), ("rejected", 0)]
        assert await c.state(kept) == await c.state(dropped) == DOWN
        flags = await c.owner.fetch("SELECT is_admin_review_needed, review_reason IS NULL AS no_reason FROM document WHERE doc_id = ANY($1) ORDER BY doc_id = $2 DESC", [kept, dropped], kept)
        assert [tuple(r) for r in flags] == [(True, False), (False, True)]  # 닫힌 판의 검수 표시도 함께 꺼짐
    on_folder(go)


def test_the_company_may_only_count_and_a_store_that_fails_is_asked_again(on_s3, monkeypatch):
    async def go(c):
        doc_id, *_ = await c.some(3)
        c.remove(doc_id)
        await c.setting(close_removed=False)
        assert (await c.cycle())["held"] == 1 and await c.waiting() == 0
        await c.setting()  # 다음 주기부터
        assert (await c.cycle())["held"] == 0 and await c.waiting() == 1

        def fails(*_):
            raise StorageTransientError("끊김")
        with monkeypatch.context() as m:
            m.setattr(OriginalStore, "removed", fails)
            await c.work()
        job = await c.owner.fetchrow("SELECT job_status, attempt_count FROM pipeline_job")
        assert tuple(job) == ("pending", 1) and await c.state(doc_id) == UP
        await c.owner.execute("UPDATE pipeline_job SET next_run_at = now()")
        assert await c.work() == 1 and await c.state(doc_id) == DOWN
    on_s3(go)


class LateList:
    """문서 하나의 판을 목록에 보이지 않는 S3. 그 판을 직접 물으면 있고, 답에 `head` 를 덮어씀."""

    def __init__(self, s3, doc_id: str, head: dict) -> None:
        self.s3, self.key, self.head = s3, f"{doc_id}.md", head

    def __getattr__(self, name):
        return getattr(self.s3, name)

    def get_paginator(self, _name):
        return self

    def paginate(self, **asked):
        for page in self.s3.get_paginator("list_object_versions").paginate(**asked):
            yield page | {"Versions": [version for version in page.get("Versions", ()) if version["Key"] != self.key]}

    def head_object(self, **asked):
        return self.s3.head_object(**asked) | self.head


@pytest.mark.parametrize("head, outcome", [
    ({}, "SKIP:STATE_CHANGED"), ({"VersionId": None}, "TEMP:STORE_READ"), ({"VersionId": "another-version"}, "TEMP:STORE_READ"),
], ids=["there", "missing", "other"])
def test_an_original_only_missing_from_the_list_takes_nothing_down(on_s3, head, outcome):
    """목록에 없는 판은 직접 물음(pipeline.md 5.1). 있다고 하거나 그 판이라고 확인해 주지 않으면, 대조도 워커도 지워진 것으로 보지 않음."""
    async def go(c):
        doc_id, *_ = await c.some(3)
        await c.setting()
        await c.cycle()
        late = OriginalStore(S3Storage(LateList(c.s.s3, doc_id, head), c.s.raw))
        for _ in range(4):  # 흔적 없는 지움을 내릴 만큼(30분)
            with suppress(StorageTransientError):
                assert (await c.cycle(late))["unsure"] == 1
            await c.minutes_pass(10)
        assert await c.waiting() == 0 and await c.state(doc_id) == UP

        c.remove(doc_id)
        await c.cycle()
        assert await c.waiting() == 1
        c.bring_back(doc_id)  # 워커가 보기 전에 돌아왔는데 목록에는 아직 없음
        c.store = late
        await c.work()
        assert await c.state(doc_id) == UP
        waits = await c.owner.fetchrow("SELECT job_status, attempt_count FROM pipeline_job")
        ended = await c.owner.fetchval("SELECT result_code FROM pipeline_job_result WHERE job_type = 'delete'")
        assert (waits and tuple(waits), ended) == ((("pending", 1), None) if outcome.startswith("TEMP") else (None, outcome))
    on_s3(go)


@pytest.mark.parametrize("hours_later, code", [(0, "SKIP:STATE_CHANGED"), (1, "SKIP:SUPERSEDED")])  # 새 판보다 먼저 · 나중에 처리됨
def test_a_new_version_while_the_removal_waits_wins(on_s3, hours_later, code):
    async def go(c):
        doc_id, *_ = await c.some(3)
        c.remove(doc_id)
        await c.cycle()
        await c.owner.execute("UPDATE pipeline_job SET created_at = created_at + make_interval(hours => $1)", hours_later)
        _, job_id = await c.publish("새 판이다.", doc_id, run=False)
        assert await c.work() == 2 and (await c.s.result(job_id))["outcome"] == "done"
        assert await c.owner.fetchval("SELECT result_code FROM pipeline_job_result WHERE job_type = 'delete'") == code
        assert await c.state(doc_id) == UP
        await c.cycle()
        assert await c.waiting() == 0 and await c.state(doc_id) == UP
    on_s3(go)


def test_a_version_without_a_number_is_not_compared(on_s3):
    """버전 관리를 껐던 동안 올린 판(`null`)은 같은 이름을 덮어써 어느 글인지 알 수 없음."""
    async def go(c):
        doc_id, *_ = await c.some(3)
        await c.owner.execute("ALTER TABLE document_intake DISABLE TRIGGER USER")
        await c.owner.execute("UPDATE document_intake SET object_version_id = 'null' WHERE doc_lineage_key = $1", doc_id)
        c.remove(doc_id)
        assert (await c.wait_out())["since"] == {} and await c.waiting() == 0
    on_s3(go)


def test_a_purged_original_put_back_stays_marked(on_folder, monkeypatch):
    """퇴사자 폐기가 지운 원본은 다시 놓아도 있는 것으로 돌리지 않음. 함께 돌아온 다른 원본은 돌림."""
    async def go(c):
        doc_id, other, *_ = await c.some(5)
        c.remove(doc_id)
        c.remove(other)
        await c.wait_out()
        await c.work()
        [version] = await c.owner.fetch("SELECT object_version_id FROM document_intake WHERE doc_lineage_key = $1 AND kind = 'ingest'", doc_id)

        async def purged(conn):
            return {(doc_id, version[0])}
        with monkeypatch.context() as m:
            m.setattr("rag_pipeline.store_gone.purged_originals", purged)
            c.bring_back(doc_id)
            c.bring_back(other)
            await c.cycle()
        marked = "SELECT count(*) FROM document_intake WHERE original_gone_at IS NOT NULL"
        assert await c.owner.fetchval(marked) == 1
        async with c.s.pipe_pool.acquire() as conn:
            assert await accounts.purged_originals(conn) == set()
        await c.cycle()
        assert await c.owner.fetchval(marked) == 0
    on_folder(go)


def test_a_database_before_the_increment_only_counts(on_s3):
    async def go(c):
        doc_id, *_ = await c.some(3)
        c.remove(doc_id)
        await c.owner.execute(UNDO.read_text(encoding="utf-8"))
        await c.cycle()
        assert await c.waiting() == 0 and await c.state(doc_id) == UP
    on_s3(go)


def test_a_cycle_that_cannot_read_its_setting_changes_nothing(on_s3):
    async def go(c):
        doc_id, *_ = await c.some(3)
        c.remove(doc_id)
        await c.owner.execute("ALTER TABLE system_setting DROP CONSTRAINT chk_system_setting_original_reconcile")
        await c.setting(max_removed=0)
        with pytest.raises(ValueError):
            await c.cycle()
        assert await c.waiting() == 0 and await c.state(doc_id) == UP
    on_s3(go)


def test_two_workers_take_one_removal_once(on_s3):
    async def go(c):
        doc_id, *_ = await c.some(3)
        c.remove(doc_id)
        await asyncio.gather(*(reconcile_originals(c.s.pipe_pool, c.store, timeout_s=5, period_s=PERIOD) for _ in range(3)))
        assert await c.waiting() == 1 and await recent_missing(c.owner, c.store) == ([], False)
        assert await c.work() == 1 and await c.state(doc_id) == DOWN
    on_s3(go)


def test_disabling_close_removed_during_store_check_keeps_document_published(on_s3, monkeypatch):
    async def go(c):
        doc_id, *_ = await c.some(3)
        c.remove(doc_id)
        await c.cycle()
        assert await c.waiting() == 1
        loop = asyncio.get_running_loop()
        real_removed = OriginalStore.removed

        def flip_and_check(self, d, v):
            asyncio.run_coroutine_threadsafe(c.setting(close_removed=False), loop).result()
            return real_removed(self, d, v)

        with monkeypatch.context() as m:
            m.setattr(OriginalStore, "removed", flip_and_check)
            assert await c.work() == 1
        assert await c.state(doc_id) == UP
        assert await c.owner.fetchval("SELECT current_version_id IS NOT NULL FROM document WHERE doc_id = $1", doc_id) is True
        assert await c.owner.fetchval("SELECT result_code FROM pipeline_job_result WHERE job_type = 'delete'") == "SKIP:STATE_CHANGED"
        assert await c.audits() == []
    on_s3(go)
