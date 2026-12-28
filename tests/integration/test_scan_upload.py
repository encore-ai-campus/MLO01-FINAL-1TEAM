"""스캔본 PDF 를 올려 검수까지: 실제 계정 · 저장소와 흉내 읽기 서버. 읽지 못한 문서는 게시되지 않고, 그림은 어디에도 남지 않음."""
import asyncio
import json
import os
import subprocess
import uuid

from convert_files import lines, pdf
from formats_common import FIRST
from reading_server import needs, reading_server
from test_upload_convert import on_site, tokenizer  # noqa: F401  (고정물)

from rag_pipeline.server_check import sample
from rag_shared.text_reading.client import text_reader
from rag_shared.text_reading.settings import TextReadingSettings

WHOLE = (595, 842)
RED = "1 0 0 rg 100 750 40 40 re f\n"
MIXED = pdf(lines(f"제1조(정산) {FIRST}"), (RED, (595, 700), []))  # 글자 쪽과, 붉은 도장이 있는 스캔 쪽
SCANNED = pdf(("", WHOLE, []))
JOB = "SELECT job_status, attempt_count FROM pipeline_job WHERE job_id = $1"


def reader_of(server):
    return text_reader(TextReadingSettings(text_reading_origin=server.url, text_reading_timeout_s=5))


async def scan_setting(s, **changes):
    value = {"enabled": True, "max_pages": 100, "timeout_seconds": 600} | changes
    await s.owner.execute("INSERT INTO system_setting (setting_key, setting_value) VALUES ('scan', $1::jsonb)"
                          " ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value", json.dumps(value))


def test_a_scan_waits_for_review_even_from_a_person_who_publishes_at_once(on_site, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setenv("TMPDIR", str(tmp_path))

    async def go(s):
        needs("lsof")  # DB 와 저장소가 있을 때만 찾음
        with reading_server() as server:
            corners = [[[left, top], [left + 200, top], [left + 200, top + 30], [left, top + 30]] for top in (600, 660, 720) for left in (200, 900)]
            server.finds(["제2조(한도)", "9OO1O1-1234567", "팀장", "300만원 이하", "본부장", "3,000만원 이하"], corners)
            reader = reader_of(server)
            job = await s.accepted("규정.pdf", MIXED, "company_admin")
            assert not await s.owner.fetchval("SELECT requires_review FROM document_intake")  # 접수 때는 바로 게시할 사람
            server.go.clear()
            working = asyncio.create_task(s.run(w=s.worker(text_reader=reader)))
            assert await asyncio.to_thread(server.arrived.wait, 10)
            opened = subprocess.run(["lsof", "-a", "-d", "0-999", "-p", str(os.getpid()), "-Ftn"], capture_output=True, text=True).stdout
            assert str(tmp_path) not in opened and list(tmp_path.iterdir()) == []  # 읽는 동안에도
            server.go.set()
            await working
            await reader.close()
            [(path, body)] = server.received
            assert path == "/ocr" and server.pictures[0].startswith(b"\xff\xd8") and body["fileType"] == 1
        assert list(tmp_path.iterdir()) == []
        version = await s.version(job["doc_id"])
        assert version["version_status"] == "pending_review" and await s.owner.fetchval("SELECT current_version_id FROM document WHERE doc_id = $1", job["doc_id"]) is None
        assert "| 팀장 | 300만원 이하 |" in version["raw_markdown"] and FIRST in version["raw_markdown"]
        shown = (await s.call("GET", f"/{job['doc_id']}")).json()["pending"]["warnings"]
        assert {"WARN:CONVERT_SCANNED_PAGE:1:p2", "WARN:CONVERT_STAMP:1:p2", "WARN:CONVERT_MAYBE_TABLE:1:p2",
                "WARN:CONVERT_PII_RESIDENT_REGISTRATION_NUMBER:1:p2"} <= set(shown)
        assert (await s.status(job["job_id"], "company_admin"))["status"] == "pending_review"
    on_site(go)


def test_a_reader_that_fails_on_the_picture_is_tried_again_and_nothing_is_published(on_site, caplog):  # noqa: F811
    async def go(s):
        job = await s.accepted("규정.pdf", SCANNED, "company_admin")
        with reading_server() as server:  # 물음에는 답하는데 이 문서의 그림에서만 실패
            server.fails_on, reader = lambda picture: picture != sample(), reader_of(server)
            worker = s.worker(text_reader=reader)
            for attempt in (1, 2, 3):
                await s.run(w=worker)
                assert tuple(await s.owner.fetchrow(JOB, uuid.UUID(job["job_id"]))) == ("pending", attempt) and await s.advisory_locks() == 0
                await s.owner.execute("UPDATE pipeline_job SET next_run_at = now()")
            await s.run(w=worker)
            assert [picture == sample() for picture in server.pictures] == [False] + [True, False] * 3
        assert (await s.result(job["job_id"]))["result_code"] == "TEMP:RETRY_EXHAUSTED:TEMP:TEXT_READING_SERVER_ERROR"
        view = await s.status(job["job_id"], "company_admin")
        assert view["status"] == "failed" and await s.owner.fetchval("SELECT count(*) FROM document_version WHERE doc_id = $1", job["doc_id"]) == 0
        assert {r.code for r in caplog.records if getattr(r, "event", None) == "worker.retry"} == {"TEMP:TEXT_READING_SERVER_ERROR"}
        with reading_server() as server:  # 규격이 틀린 답은 다시 해도 같음
            server.answer, wrong = b"{}", reader_of(server)
            bad = await s.accepted("규정.pdf", SCANNED, "company_admin", title="틀린 답")
            await s.run(w=s.worker(text_reader=wrong))
            await wrong.close()
        assert (await s.result(bad["job_id"]))["result_code"] == "OPS:TEXT_READING_BAD_ANSWER"
        with reading_server() as server:  # 살아난 뒤에 다시 올리면 됨
            server.says("제1조(목적) 여비를 정한다.", top=600)
            back = reader_of(server)
            again = await s.accepted("규정.pdf", SCANNED, "company_admin", title="다시")
            await s.run(w=s.worker(text_reader=back))
            await back.close()
        assert (await s.version(again["doc_id"]))["version_status"] == "pending_review"
        await reader.close()
    on_site(go)


def test_the_company_s_setting_is_the_one_at_the_time_of_the_job(on_site):  # noqa: F811
    async def go(s):
        async def result(**worker):
            job = await s.accepted("규정.pdf", pdf(("", WHOLE, []), ("", WHOLE, [])), title=f"규정 {uuid.uuid4().hex}")
            await s.run(w=s.worker(**worker))
            return (await s.result(job["job_id"]))["result_code"]
        with reading_server() as server:
            server.says("제1조(목적) 여비를 정한다.", top=600)
            reader = reader_of(server)
            assert await result() == "DATA:CONVERT_SCANNED"  # 주소가 없음
            await scan_setting(s, enabled=False)
            assert await result(text_reader=reader) == "DATA:CONVERT_SCANNED"
            await scan_setting(s, max_pages=1)
            assert await result(text_reader=reader) == "DATA:CONVERT_SCAN_TOO_MANY_PAGES" and server.received == []
            await scan_setting(s, max_pages=2)
            assert await result(text_reader=reader) is None and len(server.received) == 2
            await reader.close()
    on_site(go)
