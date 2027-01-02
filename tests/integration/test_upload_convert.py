"""문서 형식 업로드의 워커 단계: 바꾼 글이 검수 대기로 들어가고, 한 번에 하나만 바꾸고, 실패해도 다음 작업이 돎."""
import asyncio
import json
import uuid

import asyncpg
import pytest
from company_rules import COMPANIES
from convert_files import NO_COPY, docx, lines, p, pdf
from fakes import real_tokenizer_path
from formats_common import CLEAN_FILES, FILES, FIRST, FORM, SECOND, site
from integration_common import MIGRATIONS
from test_api_documents_admin import _as
from test_ingest_reservation_recovery import rustfs
from test_pipeline_worker import CountingEmbedder

from rag_api.knowledge_engine.pg_backend import build_search
from rag_api.rules import values
from rag_pipeline import convert_step
from rag_pipeline.convert.errors import NOTICE, Converted, Limits
from rag_pipeline.intake_store import PgIntake, ReservationChanged
from rag_pipeline.job_setting import JobError
from rag_pipeline.original import unpack
from rag_pipeline.reconcile import reconcile_reservations
from rag_pipeline.storage import OriginalStore, S3Storage
from rag_shared.embed_tokens import load_tokenizer
from rag_shared.policy_settings import read_policy

UNDO = MIGRATIONS.parents[1] / "proposals" / "v2.4" / "upload-formats-review.rollback.sql"
OLD_GUARD = "530646f00a9f9f57ed7176996b25412e075d735fa03439948b764c179fee0e65"  # 증분 20261226_04 의 감사 가드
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


REVIEW_OFF, REVIEW_ON = COMPANIES["라: 부서 관리자의 검수를 끔"], COMPANIES["기본값"]
EVERY_FORMAT = {"md": f"## 제1조(정산)\n{FIRST}\n\n## 제2조(기한)\n{SECOND}\n".encode(), **CLEAN_FILES}


async def store(s, key, value):
    await s.owner.execute("INSERT INTO system_setting (setting_key, setting_value) VALUES ($1, $2::jsonb)"
                          " ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value", key, json.dumps(value))


async def company(s, rules):
    """회사가 올리기 규칙을 바꾸고 접수 앱도 새 값을 봄."""
    await store(s, "upload_review_permissions", rules)
    async with s.pipe_pool.acquire() as conn:
        s.apps[0].state.settings_snapshot.upload_review_permissions = await read_policy(conn, "upload_review_permissions")


async def employee_sees(s, doc_id) -> str:
    """직원이 원문 보기 · 문서 찾기 · 이전 자료 검색에서 받는 글."""
    state = s.apps[1].state
    search = build_search(state.pool, CountingEmbedder(), state.cfg)
    state.engine, state.archive, state.rules, state.departments = search.engine, search.archive, values.load(), {"FIN": "재무팀"}
    opened = await s.admin.get(f"/api/v1/documents/{doc_id}", headers=_as("emp"))
    assert opened.status_code in (200, 404)
    found = [await s.admin.post(f"/api/v1/search/{where}", json={"query": "출장비 정산 영수증 규정"}, headers=_as("emp"))
             for where in ("documents", "archive")]
    assert [r.status_code for r in found] == [200, 200]
    return (opened.text if opened.status_code == 200 else "") + "".join(r.text for r in found)


async def exempt(s, name, title="새 규정", **form) -> dict:
    """검수를 끈 부서 관리자가 올림. 접수 기록에는 검수하지 않는다고 남음."""
    got = await s.accepted(f"규정.{name}", EVERY_FORMAT[name], "fin", title=title, **form)
    assert await s.owner.fetchval("SELECT requires_review FROM document_intake i JOIN pipeline_job j USING (intake_id) WHERE j.job_id = $1",
                                  uuid.UUID(got["job_id"])) is False
    return got


async def published(s) -> tuple[str, uuid.UUID]:
    """게시된 문서 하나(부서 관리자가 새 판을 올릴 것)."""
    doc_id = (await s.accepted("여비규정.md", MD.format("첫").encode(), "company_admin"))["doc_id"]
    await s.run()
    return doc_id, (await s.version(doc_id))["version_id"]


@pytest.mark.parametrize("when", ["waiting", "embedded", "retried"])
@pytest.mark.parametrize("name", EVERY_FORMAT)
def test_review_turned_on_holds_what_was_taken_without_it(on_site, name, when):
    """검수 없이 접수한 새 문서와 새 판. 게시하기 전에 그 사람의 검수를 켜면 형식과 상관없이 둘 다 검수 대기이고, 직원에게는 앞 판만 보임."""
    async def go(s):
        kept, old = await published(s)
        await company(s, REVIEW_OFF)
        jobs = [await exempt(s, name), await exempt(s, name, "여비 규정", mode="new_version", doc_id=kept)]
        if when == "waiting":
            await company(s, REVIEW_ON)

        async def before_publish(conn, job, plan):
            if when == "embedded":
                await company(s, REVIEW_ON)
            elif when == "retried" and job.attempt_count == 0:
                raise JobError("TEMP:EMBED_TIMEOUT")
        w = s.worker(hooks={"before_publish": before_publish})
        await s.run(2, w)
        if when == "retried":
            await company(s, REVIEW_ON)
            await s.owner.execute("UPDATE pipeline_job SET next_run_at = now()")
            await s.run(2, w)
        for job in jobs:
            v = await s.version(job["doc_id"])
            assert (v["version_status"], v["source_format"]) == ("pending_review", name)
            assert (await s.status(job["job_id"]))["status"] == "pending_review"
            flags = await s.owner.fetchrow("SELECT is_admin_review_needed, review_reason FROM document WHERE doc_id = $1", job["doc_id"])
            assert tuple(flags) == (True, "manual_review")
            shown = await employee_sees(s, job["doc_id"])
            assert "첫번째 규정이다." in shown and FIRST not in shown and SECOND not in shown and "새 규정" not in shown
        assert await s.owner.fetchval("SELECT current_version_id FROM document WHERE doc_id = $1", kept) == old
        assert {r["version_id"] for r in await s.owner.fetch("SELECT version_id FROM chunk")} == {old}
        assert await s.owner.fetchval("SELECT count(*) FROM review_task WHERE status = 'pending' AND task_type = 'doc_classify'") == 2
        version = (await s.version(kept))["version_id"]
        assert (await s.call("POST", f"/{kept}/versions/{version}/approve", json={})).status_code == 202
        await s.run()
        assert FIRST in await employee_sees(s, kept)
    on_site(go)


@pytest.mark.parametrize("name", ["md", "pdf"])
@pytest.mark.parametrize("change", ["role = 'employee'", "dept_code = 'HR'", "status = 'inactive'"])
def test_the_document_of_someone_who_lost_the_right_waits_for_review(on_site, name, change):
    """접수 뒤에 역할이 내려가거나 부서가 바뀌거나 계정이 꺼진 사람의 문서. 설정은 그대로."""
    async def go(s):
        await company(s, REVIEW_OFF)
        got = await exempt(s, name)
        await s.owner.execute(f"UPDATE user_account SET {change} WHERE user_id = $1", s.contexts["fin"].user_id)
        await s.run()
        assert (await s.version(got["doc_id"]))["version_status"] == "pending_review"
        assert await s.owner.fetchval("SELECT count(*) FROM chunk") == 0
    on_site(go)


def test_a_version_of_a_document_whose_kind_changed_waits_for_review(on_site):
    """OJT 만 바로 게시하는 부서 관리자의 새 판이 기다리는 사이 관리 화면에서 문서가 사규가 됨. 문서는 사규로 남고, 새 판은 검수 대기."""
    async def go(s):
        kept = (await s.accepted("a.md", MD.format("첫").encode(), "company_admin", doc_type="ojt_guide"))["doc_id"]
        await s.run()
        old = (await s.version(kept))["version_id"]
        only_ojt = [r | {"doc_types": ["ojt_guide"]} if r["who"]["roles"] == ["DEPT_MANAGER"] else r for r in REVIEW_OFF["rules"]]
        await company(s, REVIEW_OFF | {"rules": only_ojt})
        await exempt(s, "docx", mode="new_version", doc_id=kept, doc_type="ojt_guide")
        await s.owner.execute("UPDATE document SET doc_type = 'official_policy' WHERE doc_id = $1", kept)
        await s.run()
        new = await s.version(kept)
        assert new["version_id"] != old and new["version_status"] == "pending_review"
        assert tuple(await s.owner.fetchrow("SELECT doc_type, current_version_id FROM document WHERE doc_id = $1", kept)) == ("official_policy", old)
    on_site(go)


async def basis(s, job) -> tuple:
    """작업 행에 남은 접수 때의 역할 · 문서 종류 · 등급."""
    return tuple(await s.owner.fetchrow("SELECT accepted_role, accepted_doc_type, accepted_security_level FROM pipeline_job WHERE job_id = $1",
                                        uuid.UUID(job["job_id"])))


async def held(s, job, old) -> None:
    """새 판은 검수 대기. 현행 판과 검색 조각은 앞의 것 그대로이고, 직원은 새 판을 원문 · 검색 · 미리보기 어디서도 못 봄."""
    doc_id = job["doc_id"]
    new = await s.version(doc_id)
    assert new["version_id"] != old and new["version_status"] == "pending_review"
    assert (await s.status(job["job_id"], "admin"))["status"] == "pending_review"
    assert await s.owner.fetchval("SELECT current_version_id FROM document WHERE doc_id = $1", doc_id) == old
    assert {r["version_id"] for r in await s.owner.fetch("SELECT version_id FROM chunk WHERE doc_id = $1", doc_id)} == {old}
    seen = await employee_sees(s, doc_id)
    assert "첫번째 규정이다." in seen and FIRST not in seen and SECOND not in seen
    for preview in ("markdown", "diff"):
        res = await s.call("GET", f"/{doc_id}/versions/{new['version_id']}/{preview}", "emp")
        assert res.status_code in (403, 404) and FIRST not in res.text


@pytest.mark.parametrize("name", ["md", "pdf"])
def test_a_changed_role_waits_for_review_even_when_both_roles_publish_at_once(on_site, name):
    """부서 관리자로 접수한 새 문서와 새 판이 기다리는 사이 시스템 관리자가 됨. 두 역할 모두 바로 게시하는 회사라 다시 판정하면 걸리지 않음."""
    async def go(s):
        kept, old = await published(s)
        await company(s, REVIEW_OFF)
        new, version = await exempt(s, name), await exempt(s, name, "여비 규정", mode="new_version", doc_id=kept)
        s.contexts["fin"] = s.contexts["fin"].model_copy(update={"role": "ADMIN"})
        await s.owner.execute("UPDATE user_account SET role = 'admin' WHERE user_id = $1", s.contexts["fin"].user_id)
        await s.run(2)
        await held(s, version, old)
        assert (await s.version(new["doc_id"]))["version_status"] == "pending_review"
        again = await exempt(s, name)
        await s.run()
        assert (await s.version(again["doc_id"]))["version_status"] == "active"  # 바뀐 역할로 접수한 것은 바로 게시
    on_site(go)


@pytest.mark.parametrize("name", ["md", "pdf"])
def test_a_changed_kind_waits_for_review_even_when_both_kinds_are_published_at_once(on_site, name):
    """OJT 새 판이 기다리는 사이 문서가 사규가 됨. 올린 전사 관리자는 종류도 바꾸고 두 종류 모두 바로 게시해, 다시 판정하면 걸리지 않음. 문서의 종류는 바꾼 그대로."""
    async def go(s):
        kept = (await s.accepted("a.md", MD.format("첫").encode(), "company_admin", doc_type="ojt_guide"))["doc_id"]
        await s.run()
        old = (await s.version(kept))["version_id"]
        job = await s.accepted(f"규정.{name}", EVERY_FORMAT[name], "company_admin", mode="new_version", doc_id=kept, doc_type="ojt_guide")
        await s.owner.execute("UPDATE document SET doc_type = 'official_policy' WHERE doc_id = $1", kept)
        await s.run()
        await held(s, job, old)
        assert await s.owner.fetchval("SELECT doc_type FROM document WHERE doc_id = $1", kept) == "official_policy"
        other, _ = await published(s)
        assert (await s.version(other))["version_status"] == "active"  # 사규도 바로 게시하는 사람
    on_site(go)


def test_a_kind_the_uploader_changes_is_published_at_once(on_site):
    """OJT 문서에 사규 새 판을 올림. 작업 행에는 올린 판이 아니라 그때 문서의 종류가 남아, 기다리는 사이 바뀐 것이 없으면 검수로 가지 않음."""
    async def go(s):
        kept = (await s.accepted("a.md", MD.format("첫").encode(), "company_admin", doc_type="ojt_guide"))["doc_id"]
        await s.run()
        job = await s.accepted("규정.md", EVERY_FORMAT["md"], "company_admin", mode="new_version", doc_id=kept, doc_type="official_policy")
        assert await basis(s, job) == ("company_admin", "ojt_guide", "B")
        await s.run()
        assert (await s.version(kept))["version_status"] == "active"
        assert await s.owner.fetchval("SELECT doc_type FROM document WHERE doc_id = $1", kept) == "official_policy"
    on_site(go)


@pytest.mark.parametrize("lost", ["accepted_role = NULL, accepted_doc_type = NULL", "accepted_doc_type = NULL",
                                  "accepted_security_level = NULL, accepted_allowed_depts = NULL"], ids=["before the release", "kind", "grade"])
def test_a_job_without_what_the_intake_saw_waits_for_review(on_site, lost):
    async def go(s):
        kept, old = await published(s)
        await company(s, REVIEW_OFF)
        job = await exempt(s, "md", "여비 규정", mode="new_version", doc_id=kept)
        await s.owner.execute(f"UPDATE pipeline_job SET {lost}")
        await s.run()
        await held(s, job, old)
    on_site(go)


def test_the_intake_keeps_what_it_saw_until_the_job_is_published(on_site, monkeypatch):
    """새 문서는 종류를 남기지 않고, 새 판은 그때 문서의 종류를 남김(올린 판의 종류가 아님). 접수가 끊겨 대조가 이은 작업과 다시 하는 작업에도 그대로라 바로 게시."""
    async def go(s):
        kept, _ = await published(s)
        await company(s, REVIEW_OFF)
        jobs = [await exempt(s, "md"), await exempt(s, "md", "여비 규정", mode="new_version", doc_id=kept)]
        assert [await basis(s, j) for j in jobs] == [("dept_manager", None, "B"), ("dept_manager", "official_policy", "B")]
        await s.run(2)

        async def lost(self, job, **kw):
            raise OSError("cut")
        with monkeypatch.context() as m:
            m.setattr(PgIntake, "record_intake", lost)
            assert (await s.upload("b.md", MD.format("둘").encode(), **FORM | {"mode": "new_version", "doc_id": kept})).status_code == 503
        await s.owner.execute("UPDATE pipeline_job SET reservation_put_started_at = now() - interval '11 minutes'")
        await reconcile_reservations(s.pipe_pool, OriginalStore(S3Storage(s.s3, s.raw)))

        async def before_publish(conn, job, plan):
            if job.attempt_count == 0:
                raise JobError("TEMP:EMBED_TIMEOUT")
        w = s.worker(hooks={"before_publish": before_publish})
        await s.run(1, w)
        row = await s.owner.fetchrow("SELECT job_id, attempt_count FROM pipeline_job")
        assert row["attempt_count"] == 1 and await basis(s, {"job_id": str(row["job_id"])}) == ("dept_manager", "official_policy", "B")
        await s.owner.execute("UPDATE pipeline_job SET next_run_at = now()")
        await s.run(1, w)
        last = await s.version(kept)
        assert last["version_status"] == "active" and "둘번째 규정이다." in last["raw_markdown"]
    on_site(go)


@pytest.mark.parametrize("name", EVERY_FORMAT)
def test_what_was_taken_for_review_is_reviewed_even_when_it_is_turned_off(on_site, name):
    async def go(s):
        got = await s.accepted(f"규정.{name}", EVERY_FORMAT[name], "fin")
        await company(s, REVIEW_OFF)
        await s.run()
        assert (await s.version(got["doc_id"]))["version_status"] == "pending_review"
    on_site(go)


@pytest.mark.parametrize("name", EVERY_FORMAT)
def test_while_nothing_changes_it_is_published_at_once(on_site, name):
    """검수를 끈 부서 관리자는 새 문서도 새 판도 바로 게시, 검수가 켜진 시스템 관리자는 검수 대기. 접수 뒤에 회사가 그 형식을 그만 받아도 같음(형식은 보지 않음)."""
    async def go(s):
        kept, _ = await published(s)
        await company(s, REVIEW_OFF | {"rules": [r for r in REVIEW_OFF["rules"] if r["who"]["roles"] != ["ADMIN"]] + [r for r in REVIEW_ON["rules"] if r["who"]["roles"] == ["ADMIN"]]})
        jobs = [await exempt(s, name), await exempt(s, name, "여비 규정", mode="new_version", doc_id=kept), await s.accepted(f"규정.{name}", EVERY_FORMAT[name], "admin", title="다른 규정")]
        await setting(s, allowed=["md"])
        await s.run(3)
        assert [(await s.version(j["doc_id"]))["version_status"] for j in jobs] == ["active", "active", "pending_review"]
        assert FIRST in await employee_sees(s, kept)
    on_site(go)


def test_a_version_waiting_for_review_is_not_replaced_when_review_is_back_on(on_site):
    async def go(s):
        first = await s.accepted("규정.docx", FILES["docx"])
        await s.run()
        waiting = (await s.version(first["doc_id"]))["version_id"]
        await company(s, REVIEW_OFF)
        second = await exempt(s, "pdf", mode="new_version", doc_id=first["doc_id"])
        await company(s, REVIEW_ON)
        await s.run()
        assert (await s.result(second["job_id"]))["result_code"] == "DATA:PENDING_REVIEW_EXISTS"
        v = await s.version(first["doc_id"])
        assert (v["version_id"], v["version_status"]) == (waiting, "pending_review")
    on_site(go)


@pytest.mark.parametrize("name", ["md", "docx"])
def test_a_setting_that_cannot_be_read_sends_it_to_review(on_site, name):
    """틀린 값이면 워커가 쥔 앞의 값(검수 끔)으로 게시하지 않음."""
    async def go(s):
        await s.owner.execute("ALTER TABLE system_setting DROP CONSTRAINT chk_system_setting_upload_review_permissions")
        await company(s, REVIEW_OFF)
        before = await exempt(s, name, "앞 규정")
        await s.run()
        assert (await s.version(before["doc_id"]))["version_status"] == "active"
        got = await exempt(s, name)
        await store(s, "upload_review_permissions", [1])
        await s.run()
        assert (await s.version(got["doc_id"]))["version_status"] == "pending_review"
    on_site(go)


def test_the_worker_reads_only_who_uploaded(on_site):
    """워커의 DB 계정이 `user_account` 에서 읽는 칸(증분 20261227_05 · 20261229_01 · 20261231_02 · 20261231_13). 비밀번호 · AD ID 는 거부."""
    async def go(s):
        async with s.pipe_pool.acquire() as conn:
            assert await conn.fetch("SELECT user_id, status, role, dept_code, extra_depts, access_end_date, name FROM user_account")
            for column in ("password_hash", "external_ad_id", "*"):
                with pytest.raises(asyncpg.InsufficientPrivilegeError):
                    await conn.fetch(f"SELECT {column} FROM user_account")
    on_site(go)


def test_the_worker_publishes_after_the_undo_and_the_increment_again(on_site):
    """앞 앱으로 되돌리는 SQL 을 돌리고 증분 20261227_06 만 다시 넣음(05 는 다시 적용되지 않음). 권한을 손대지 않아도 새 워커가 바로 게시."""
    async def go(s):
        shape = "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = 'chk_system_setting_upload_formats'"
        guard = "SELECT encode(sha256(convert_to(prosrc, 'UTF8')), 'hex') FROM pg_proc WHERE oid = 'v21_guard_audit_action()'::regprocedure"
        newest, new_guard = await s.owner.fetchval(shape), await s.owner.fetchval(guard)
        await s.owner.execute(UNDO.read_text(encoding="utf-8"))
        undone = await s.owner.fetchval(shape)
        assert undone != newest
        assert await s.owner.fetchval(guard) == OLD_GUARD != new_guard  # 앞 PIPE 는 기동할 때 이 가드만 받음
        await s.owner.execute(f"BEGIN; SET LOCAL ROLE rag_db_migrator; {(MIGRATIONS / '20261227_06_doc_align.sql').read_text(encoding='utf-8')} COMMIT")
        reapplied = await s.owner.fetchval(shape)
        assert reapplied != undone and "'docx'" in reapplied
        assert await s.owner.fetchval(guard) == "3fe0db8f045b1d739740c7727cddf05bb70403af5598cde03cd31155482a27d6"
        await company(s, REVIEW_OFF)
        got = await exempt(s, "md")
        await s.run()
        result = await s.result(got["job_id"])
        assert (result["outcome"], result["result_code"]) == ("done", None)
        assert (await s.version(got["doc_id"]))["version_status"] == "active"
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
            return (await s.status(job["job_id"], "company_admin"))["queue_position"]  # 문서 행이 없는 새 문서의 남의 작업까지 보는 사람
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
