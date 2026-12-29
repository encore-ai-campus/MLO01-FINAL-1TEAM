"""문서 형식 업로드의 워커 단계: 바꾼 글이 검수 대기로 들어가고, 한 번에 하나만 바꾸고, 실패해도 다음 작업이 돎."""
import asyncio
import json
import uuid

import pytest
from convert_files import NO_COPY, docx, lines, p, pdf
from fakes import real_tokenizer_path
from formats_common import FILES, FIRST, FORM, SECOND, site
from test_ingest_reservation_recovery import rustfs

from rag_pipeline import convert_step
from rag_pipeline.convert.errors import NOTICE, Converted, Limits
from rag_pipeline.intake_store import PgIntake, ReservationChanged
from rag_pipeline.original import unpack
from rag_pipeline.reconcile import reconcile_reservations
from rag_pipeline.storage import OriginalStore, S3Storage
from rag_shared.embed_tokens import load_tokenizer

MD = "## 제1조 (목적)\n{}번째 규정이다.\n"


@pytest.fixture(scope="module")
def tokenizer():
    return load_tokenizer(real_tokenizer_path())


@pytest.fixture
def on_site(tokenizer):
    """`on_site(async fn(site))`."""
    def run(fn):
        async def go(s3, raw):
            async with site(s3, raw, tokenizer) as s:
                await fn(s)
                assert await s.advisory_locks() == 0  # 어떤 끝에서도 잠금이 남지 않음
        with rustfs() as fixture:
            asyncio.run(go(*fixture))
    return run


async def setting(s, **changes):
    value = {"allowed": ["md", "docx", "hwpx", "pdf"], "max_pages": 300, "timeout_seconds": 60} | changes
    await s.owner.execute("INSERT INTO system_setting (setting_key, setting_value) VALUES ('upload_formats', $1::jsonb)"
                          " ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value", json.dumps(value))


@pytest.mark.parametrize("name", FILES)
def test_a_document_becomes_a_version_waiting_for_review(on_site, name):
    """관리자가 올려도 검수 대기. 조문의 본문이 조각에 있고, 번호가 칸으로 나뉜 표는 종류만 경고하고, 원본은 바이트 그대로."""
    async def go(s):
        got = await s.accepted(f"여비규정.{name.upper()}", FILES[name], "admin")
        await s.run()
        v = await s.version(got["doc_id"])
        assert (v["version_status"], v["source_format"]) == ("pending_review", name)
        assert "WARN:CONVERT_PII_PHONE_NUMBER:1" in v["convert_warnings"] and all(NOTICE.fullmatch(w) for w in v["convert_warnings"])
        chunks = {r["section_path"]: r["content"] for r in await s.owner.fetch("SELECT section_path, content FROM chunk_history WHERE version_id = $1", v["version_id"])}
        assert any(FIRST in c and "제1조" in path for path, c in chunks.items()) and any(SECOND in c and "제2조" in path for path, c in chunks.items())
        intake = await s.owner.fetchrow("SELECT * FROM document_intake WHERE doc_lineage_key = $1", got["doc_id"])
        assert (intake["source_format"], intake["requires_review"], intake["warnings"]) == (name, True, [])
        obj = s.s3.get_object(Bucket=s.raw, Key=f"{got['doc_id']}.md")
        assert obj["ContentType"] == "application/octet-stream" and unpack(obj["Body"].read()).file == FILES[name]
        detail = json.loads(await s.owner.fetchval("SELECT detail_json::text FROM auth_audit_log WHERE action = 'doc_upload'"))
        assert detail["source_format"] == name and "여비규정" not in json.dumps(detail, ensure_ascii=False)
        # 같은 파일을 다시: 바뀐 글이 같아 건너뜀. 반려된 뒤라도 같음
        await s.owner.execute("UPDATE document_version SET version_status = 'rejected' WHERE version_id = $1", v["version_id"])
        again = await s.accepted(f"다른이름.{name}", FILES[name], "admin", mode="new_version", doc_id=got["doc_id"])
        await s.run()
        assert (await s.result(again["job_id"]))["result_code"] == "SKIP:UNCHANGED"
    on_site(go)


@pytest.mark.parametrize("name", FILES)
def test_a_new_version_is_not_searched_until_it_is_approved(on_site, name):
    """관리자가 게시된 문서의 새 판을 올리고 부서 관리자가 승인함(설정은 기본값). 승인 전에는 현행 판과 검색이 읽는 `chunk` 가 앞 판 그대로."""
    async def go(s):
        async def stored(table):
            rows = await s.owner.fetch(f"SELECT version_id, content FROM {table} WHERE doc_id = $1", doc_id)
            return {r["version_id"] for r in rows}, "\n".join(r["content"] for r in rows)
        current = "SELECT current_version_id FROM document WHERE doc_id = $1"
        doc_id = (await s.accepted("여비규정.md", MD.format("첫").encode(), "company_admin"))["doc_id"]
        await s.run()
        old = (await s.version(doc_id))["version_id"]
        assert await s.owner.fetchval(current, doc_id) == old
        await s.accepted(f"여비규정.{name}", FILES[name], "admin", mode="new_version", doc_id=doc_id)
        await s.run()
        new = await s.version(doc_id)
        assert new["version_id"] != old and new["version_status"] == "pending_review"
        assert await s.owner.fetchval(current, doc_id) == old
        versions, text = await stored("chunk")
        assert versions == {old} and "첫번째 규정이다." in text and FIRST not in text and SECOND not in text
        versions, text = await stored("chunk_history")
        assert versions == {new["version_id"]} and FIRST in text and SECOND in text
        assert (await s.call("POST", f"/{doc_id}/versions/{new['version_id']}/approve", "fin", json={})).status_code == 202
        await s.run()
        assert await s.owner.fetchval(current, doc_id) == new["version_id"]
        versions, text = await stored("chunk")
        assert versions == {new["version_id"]} and FIRST in text and SECOND in text
    on_site(go)


def test_one_document_converts_while_other_jobs_go_on_in_order(on_site, monkeypatch):
    """워커 둘. 하나가 바꾸는 동안 다른 하나는 바꿀 것이 없는 작업만 고르고, 기다리는 문서의 행은 건드리지 않음."""
    async def go(s):
        busy, finish, seen = asyncio.Event(), asyncio.Event(), []

        async def slow(file, kind, limits, reading):
            seen.append(file)
            busy.set()
            assert await s.owner.fetchval("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND usename = 'rag_pipeline'"
                                          " AND state <> 'idle'") == 0  # 바꾸는 동안 열린 트랜잭션 없음
            await finish.wait()
            return Converted("### 제1조(목적)\n\n규정이다.\n", ())
        monkeypatch.setattr(convert_step, "convert", slow)
        first, second = [await s.accepted("a.pdf", FILES["pdf"], title=f"규정 {n}") for n in range(2)]
        text = await s.accepted("b.md", MD.format(1).encode(), "company_admin", title="글 규정")
        waiting = "SELECT job_status, attempt_count, next_run_at, locked_at FROM pipeline_job WHERE job_id = $1"
        before = await s.owner.fetchrow(waiting, uuid.UUID(second["job_id"]))
        async with asyncio.timeout(20), asyncio.TaskGroup() as workers:  # 시간이 다 되면 바꾸던 워커도 함께 멈춤
            workers.create_task(s.run())
            await busy.wait()
            await s.run()  # 다른 워커: 둘째 문서를 지나 글을 처리
            assert (await s.result(text["job_id"]))["outcome"] == "done"
            async with s.pipe_pool.acquire() as conn:
                assert await s.worker().run_once(conn) is False  # 남은 것은 바꿀 문서뿐
            assert await s.owner.fetchrow(waiting, uuid.UUID(second["job_id"])) == before
            assert (await s.status(second["job_id"]))["queue_position"] == 0
            finish.set()
        await s.run()
        assert len(seen) == 2 and [(await s.result(j["job_id"]))["outcome"] for j in (first, second)] == ["done", "done"]
    on_site(go)


def test_the_place_in_line_is_the_one_the_workers_keep(on_site):
    """바꿀 문서는 앞의 모두를 세고, 글은 바꿀 문서를 지나가되 같은 문서의 앞 작업은 기다림. 접수 기록이 없는 승인 작업도 셈."""
    async def go(s):
        async def place(job):
            return (await s.status(job["job_id"], "admin"))["queue_position"]
        kept = await s.accepted("a.md", MD.format(0).encode(), title="승인할 규정")
        old = await s.accepted("a.md", MD.format(9).encode(), "company_admin", title="고칠 규정")
        await s.run(2)
        documents = [await s.accepted("a.pdf", FILES["pdf"], title="새 규정"),
                     await s.accepted("a.pdf", FILES["pdf"], mode="new_version", doc_id=old["doc_id"], title="고칠 규정")]
        text = await s.accepted("b.md", MD.format(1).encode(), "company_admin", title="글")
        behind = await s.accepted("c.md", MD.format(2).encode(), "company_admin", mode="new_version", doc_id=old["doc_id"], title="고칠 규정")
        assert [await place(j) for j in (*documents, text, behind)] == [0, 1, 0, 2]
        version = (await s.version(kept["doc_id"]))["version_id"]
        assert (await s.call("POST", f"/{kept['doc_id']}/versions/{version}/approve", json={})).status_code == 202
        after = [await s.accepted("d.md", MD.format(3).encode(), "company_admin", title="승인 뒤의 글"), await s.accepted("d.pdf", FILES["pdf"], title="승인 뒤의 문서")]
        assert [await place(j) for j in after] == [3, 6]  # 글 둘과 승인. 문서는 그 앞의 여섯 모두
        await s.owner.execute("UPDATE pipeline_job SET attempt_count = 1 WHERE job_id = $1", uuid.UUID(text["job_id"]))
        assert [await place(j) for j in (after[0], text)] == [2, 3]  # 한 번 실패한 작업은 처음 하는 작업 뒤로
    on_site(go)


def test_a_text_job_does_not_keep_the_turn(on_site):
    """쥐고 있으면 글 하나를 임베딩하는 동안 모든 문서의 변환이 기다림."""
    async def go(s):
        held = []

        async def before_publish(conn, job, plan):
            held.append(await s.advisory_locks(convert_step.CONVERT_LOCK))
        await s.accepted("a.md", MD.format(1).encode(), "company_admin")
        await s.run(w=s.worker(hooks={"before_publish": before_publish}))
        assert held == [0]
    on_site(go)


def test_without_the_turn_a_later_job_of_the_same_document_still_waits(on_site):
    async def go(s):
        doc = (await s.accepted("a.md", MD.format(1).encode(), "company_admin"))["doc_id"]
        await s.run()
        await s.accepted("a.pdf", FILES["pdf"], "admin", mode="new_version", doc_id=doc)
        await s.accepted("b.md", MD.format(2).encode(), "company_admin", mode="new_version", doc_id=doc)
        async with s.pipe_pool.acquire() as conn:
            assert await s.worker().claim(conn, may_convert=False) is None
    on_site(go)


def test_the_converter_gets_the_memory_limit_of_the_server(on_site, monkeypatch):
    async def go(s):
        seen = []

        async def spied(file, kind, limits, reading):
            seen.append(limits)
            return Converted("### 제1조(목적)\n\n규정이다.\n", ())
        monkeypatch.setattr(convert_step, "convert", spied)
        await s.accepted("a.docx", FILES["docx"])
        await s.run(w=s.worker(convert_memory_bytes=123 << 20))
        assert seen == [Limits(300, 60, memory_bytes=123 << 20, copy_ban=("복사 금지", "복제 금지"))]
    on_site(go)


def test_a_receipt_is_not_made_when_the_reservation_has_another_format(on_site, monkeypatch):
    async def go(s):
        real, refused = PgIntake.record_intake, []

        async def changed(self, job, **kw):
            await s.owner.execute("UPDATE pipeline_job SET reservation_source_format = 'docx'")
            try:
                await real(self, job, **kw)
            except ReservationChanged as e:
                refused.append(e)
                raise OSError("cut") from None
        monkeypatch.setattr(PgIntake, "record_intake", changed)
        assert (await s.upload("a.pdf", FILES["pdf"], **FORM)).status_code == 503
        assert len(refused) == 1 and await s.owner.fetchval("SELECT count(*) FROM document_intake") == 0
    on_site(go)


def test_the_turn_is_given_back_before_embedding(on_site):
    async def go(s):
        held = []

        async def before_publish(conn, job, plan):
            held.append(await s.advisory_locks(convert_step.CONVERT_LOCK))
        await s.accepted("a.docx", FILES["docx"])
        w = s.worker(hooks={"before_publish": before_publish})
        embed = w._embed

        async def spied(conn, chunks, vectors):
            await before_publish(conn, None, None)
            await embed(conn, chunks, vectors)
        w._embed = spied
        await s.run(w=w)
        assert held == [0, 0]
    on_site(go)


def test_a_file_that_cannot_be_converted_fails_once_and_the_next_job_runs(on_site, caplog):
    """이름 그대로 결과에 남고 다시 하지 않음. 로그에는 코드 · 형식 · 걸린 시간만, 문서의 글과 파일 이름은 없음."""
    async def go(s):
        secret = "비밀문장입니다"
        bad = [("a.pdf", pdf(("", (595, 842), [])), "SCANNED"), ("a.docx", docx(f"<w:p><w:ins><w:r><w:t>{secret}</w:t></w:r></w:ins></w:p>"), "TRACKED_CHANGES"),
               ("a.docx", docx(secret, newThing=f"<w:t>{secret}</w:t>"), "TEXT_LOST"),
               ("a.docx", docx(secret, header1=p("복사 금지")), "COPY_FORBIDDEN"), ("a.pdf", pdf(lines(secret), permissions=NO_COPY), "COPY_FORBIDDEN")]
        jobs = [(await s.accepted(f"{secret}.{n.split('.')[1]}", data, title="규정"), code) for n, data, code in bad]
        good = await s.accepted("b.docx", FILES["docx"])
        await s.run(6)
        for job, code in jobs:
            r = await s.result(job["job_id"])
            assert (r["outcome"], r["result_code"], r["error_message"], r["attempt_count"]) == ("failed", f"DATA:CONVERT_{code}", f"DATA:CONVERT_{code}", 0)
            view = await s.status(job["job_id"])
            assert (view["status"], view["errors"]) == ("failed", [f"DATA:CONVERT_{code}"])
        assert (await s.result(good["job_id"]))["outcome"] == "done"
        logged = [r for r in caplog.records if getattr(r, "event", None) == "worker.convert_failed"]
        assert [(r.code, r.format) for r in logged] == [(f"DATA:CONVERT_{c}", n.split(".")[1]) for n, _, c in bad]
        assert all(r.duration_ms >= 0 and r.trace_id == job["trace_id"] for r, (job, _) in zip(logged, jobs))
        left = [json.dumps(dict(r), default=str, ensure_ascii=False) for table in ("pipeline_job_result", "auth_audit_log", "document_intake")
                for r in await s.owner.fetch(f"SELECT * FROM {table}")]
        assert secret not in "".join(left) + "".join(str(vars(r)) for r in caplog.records)
    on_site(go)


def test_the_words_of_the_company_decide_what_a_header_may_say(on_site):
    """앞서 저장한 값에 칸이 없으면 기본 말로 봄. 회사가 바꾸면 다음 작업부터."""
    async def go(s):
        async def outcome(words, title):
            await setting(s, **words)
            job = await s.accepted("a.docx", docx("제1조(목적) 규정이다.", header1=p("반출금지 · 복사금지")), title=title)
            await s.run()
            return (await s.result(job["job_id"]))["result_code"]
        assert [await outcome({}, "규정 1"), await outcome({"copy_ban_words": []}, "규정 2"), await outcome({"copy_ban_words": ["반출 금지"]}, "규정 3")] == [
            "DATA:CONVERT_COPY_FORBIDDEN", None, "DATA:CONVERT_COPY_FORBIDDEN"]
    on_site(go)


def test_the_limits_are_the_ones_at_the_time_of_the_job(on_site):
    async def go(s):
        pages = pdf(lines("제1조(목적) 규정이다."), lines("제2조(적용) 모두에게 적용한다."))
        first = await s.accepted("a.pdf", pages)
        await setting(s, max_pages=1)  # 접수한 뒤에 바꿈
        await s.run()
        assert (await s.result(first["job_id"]))["result_code"] == "DATA:CONVERT_TOO_MANY_PAGES"
        await setting(s, max_pages=2)
        second = await s.accepted("a.pdf", pages, title="다른 규정")
        await s.run()
        assert (await s.result(second["job_id"]))["outcome"] == "done"
    on_site(go)


def test_a_wrong_setting_waits_without_using_a_retry_unless_a_value_is_held(on_site):
    """문서 작성 · 검수 정책과 같은 방식(`job_policy`)."""
    async def go(s):
        await s.owner.execute("ALTER TABLE system_setting DROP CONSTRAINT chk_system_setting_upload_formats")
        await s.owner.execute("INSERT INTO system_setting (setting_key, setting_value) VALUES ('upload_formats', '[1]')")
        job = await s.accepted("a.docx", FILES["docx"])
        await s.run()
        row = await s.owner.fetchrow("SELECT job_status, attempt_count FROM pipeline_job WHERE job_id = $1", uuid.UUID(job["job_id"]))
        assert tuple(row) == ("pending", 0) and await s.advisory_locks() == 0
        await setting(s)
        await s.owner.execute("UPDATE pipeline_job SET next_run_at = now()")
        await s.run()
        assert (await s.result(job["job_id"]))["outcome"] == "done"
        await s.owner.execute("UPDATE system_setting SET setting_value = '[1]' WHERE setting_key = 'upload_formats'")
        held = await s.accepted("a.docx", FILES["docx"], title="다른 규정")
        await s.run()
        assert (await s.result(held["job_id"]))["outcome"] == "done"
    on_site(go)


def test_a_converter_that_cannot_start_is_tried_again_under_its_own_name(on_site, monkeypatch):
    async def go(s):
        async def full(*args, **kw):
            raise BlockingIOError("Resource temporarily unavailable")
        job = await s.accepted("a.docx", FILES["docx"])
        row = "SELECT job_status, attempt_count FROM pipeline_job WHERE job_id = $1"
        with monkeypatch.context() as m:
            m.setattr(asyncio, "create_subprocess_exec", full)
            await s.run()
            assert tuple(await s.owner.fetchrow(row, uuid.UUID(job["job_id"]))) == ("pending", 1) and await s.advisory_locks() == 0
            await s.owner.execute("UPDATE pipeline_job SET next_run_at = now(), attempt_count = 4")
            await s.run()
        assert (await s.result(job["job_id"]))["result_code"] == "TEMP:RETRY_EXHAUSTED:TEMP:CONVERT_START"
    on_site(go)


def test_a_lost_connection_frees_the_turn_and_the_job_is_done_again(on_site, monkeypatch):
    """바꾸는 도중에 연결이 끊김: 잠금은 PG 가 풀고, 다른 워커가 이어받아 결과는 한 번."""
    async def go(s):
        real = convert_step.convert

        async def cut(file, kind, limits, reading):
            await s.owner.execute("SELECT pg_terminate_backend(pid) FROM pg_locks WHERE locktype = 'advisory' AND classid = $1"
                                  " AND database = (SELECT oid FROM pg_database WHERE datname = current_database())", convert_step.CONVERT_LOCK)
            return await real(file, kind, limits, reading)
        job = await s.accepted("a.docx", FILES["docx"])
        monkeypatch.setattr(convert_step, "convert", cut)
        with pytest.raises(Exception):  # noqa: B017 — 끊긴 연결의 오류. 상주 루프가 다시 연결함
            await s.run()
        assert await s.advisory_locks() == 0
        monkeypatch.setattr(convert_step, "convert", real)
        assert await s.worker().take_over() == 1
        await s.run()
        assert (await s.result(job["job_id"]))["outcome"] == "done"
        assert await s.owner.fetchval("SELECT count(*) FROM document_version WHERE doc_id = $1", job["doc_id"]) == 1
    on_site(go)


def test_an_upload_cut_after_the_store_keeps_its_format(on_site, monkeypatch):
    """저장한 뒤 접수를 확정하지 못한 예약: 대조가 예약의 형식으로 접수 기록을 만들고 워커가 바꿈."""
    async def go(s):
        async def lost(self, job, **kw):
            raise OSError("cut")
        with monkeypatch.context() as m:
            m.setattr(PgIntake, "record_intake", lost)
            assert (await s.upload("a.pdf", FILES["pdf"], doc_id="IT-FIN-501", title="규정", doc_type="official_policy", source_tier="1", dept_owner="FIN",
                                   allowed_depts="FIN", effective_from="2026-12-01")).status_code == 503
        await s.owner.execute("UPDATE pipeline_job SET reservation_put_started_at = now() - interval '11 minutes'")
        await reconcile_reservations(s.pipe_pool, OriginalStore(S3Storage(s.s3, s.raw)))
        intake = await s.owner.fetchrow("SELECT via, source_format, requires_review FROM document_intake")
        assert tuple(intake) == ("reconcile", "pdf", True)
        assert json.loads(await s.owner.fetchval("SELECT detail_json::text FROM auth_audit_log WHERE action = 'doc_upload'"))["source_format"] == "pdf"
        await s.run()
        assert (await s.version("IT-FIN-501"))["source_format"] == "pdf"
    on_site(go)


def test_a_receipt_that_disagrees_with_the_object_fails(on_site):
    async def go(s):
        job = await s.accepted("a.docx", FILES["docx"])
        await s.owner.execute("UPDATE document_intake SET source_format = 'pdf'")
        await s.run()
        assert (await s.result(job["job_id"]))["result_code"] == "DATA:INVALID_VALUE:file"
    on_site(go)


def test_the_reviewer_and_the_uploader_see_the_format_and_the_warnings(on_site):
    """검수 목록 · 상세는 판에서 읽어, 작업 결과가 정리된 뒤에도 보임. 진행 상태는 접수 경고와 변환 경고를 합침."""
    async def go(s):
        job = await s.accepted("a.docx", FILES["docx"], reason="연락처 010-1234-5678")
        waiting = await s.status(job["job_id"])
        assert waiting["warnings"] == job["warnings"] == ["WARN:PII_IN_REASON:phone_number"] and waiting["source_format"] == "docx"
        await s.run()
        converted = (await s.version(job["doc_id"]))["convert_warnings"]
        done = await s.status(job["job_id"])
        assert converted and (done["warnings"], done["source_format"]) == (job["warnings"] + converted, "docx")
        await s.owner.execute("DELETE FROM pipeline_job_result")
        listed = (await s.call("GET", "?view=review", "admin")).json()["documents"]
        detail = (await s.call("GET", f"/{job['doc_id']}", "fin")).json()
        for shown in (listed[0]["pending"], detail["pending"]):
            assert (shown["source_format"], shown["warnings"]) == ("docx", converted)
        await s.accepted("a.md", MD.format(1).encode(), title="글 규정")
        await s.run()
        listed = (await s.call("GET", "?view=review", "admin")).json()["documents"]
        assert [(d["pending"]["source_format"], d["pending"]["warnings"]) for d in listed] == [("docx", converted), ("md", [])]
        # 반려하면 `pending` 이 비어도 판 목록에 형식이 남아, 화면이 바뀐 글 받기를 보일지 앎
        version = detail["versions"][0]["version_id"]
        assert (await s.call("POST", f"/{job['doc_id']}/versions/{version}/reject", json={"reason": "기한이 틀림"})).status_code == 200
        after = (await s.call("GET", f"/{job['doc_id']}", "fin")).json()
        assert after["pending"] is None and [(v["version_status"], v["source_format"]) for v in after["versions"]] == [("rejected", "docx")]
    on_site(go)
