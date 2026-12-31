"""머리말 없는 개정에서 화면이 보내지 않은 값: 앞 판의 값을 잇고, 볼 수 없는 문서는 없는 문서와 똑같이 답함.
실제 rag_pipeline 계정으로 업로드 접수 → 워커 게시까지. 원천 저장소와 임베딩은 가짜."""
import asyncio

import pytest
from company_rules import ADMIN_PUBLISHES
from fakes import real_tokenizer_path
from storage_fakes import MemoryOriginalStore
from test_api_documents_admin import ADMIN_UID, DOCS, _as, _ctx, _make_app
from test_api_rate_limits import FIN, HR, http, isolated_db, role_pool
from test_document_workflow_e2e import UPLOAD, _make_pipe_app, _prepare_both
from test_pipeline_management import one, versions
from test_pipeline_worker import CountingEmbedder, doc

from rag_pipeline import ingestion, worker
from rag_shared.auth_context import get_auth_context
from rag_shared.embed_tokens import load_tokenizer
from rag_shared.version_header import split_header

KEPT = ("title", "doc_type", "source_tier", "knowledge_pack", "chapter_id", "chapter_name", "dept_owner", "allowed_depts",
        "security_level", "source_org", "source_url", "step_prev", "step_next", "required_form_id")
LINKED = ("chapter_id: ch07\nchapter_name: 정산\nsource_org: 가나 협회\nsource_url: https://example.test/a\n"
          "step_prev: [IT-FIN-971]\nstep_next: [IT-FIN-972]\nrequired_form_id: IT-FIN-971\n")


@pytest.fixture(scope="module")
def tokenizer():
    return load_tokenizer(real_tokenizer_path())


FORM = {"doc_type": "official_policy", "source_tier": "1", "knowledge_pack": "it_service", "chapter_id": "ch05",
        "chapter_name": "휴가", "dept_owner": "HR", "allowed_depts": "HR"}


class SqlSpy:
    """업로드 API 의 문서 조회가 보낸 SQL 을 `sql` 에 담는 풀."""
    def __init__(self, pool, sql):
        self.pool, self.sql = pool, sql

    async def fetchrow(self, query, *args):
        self.sql.append(query)
        return await self.pool.fetchrow(query, *args)


def scene(tokenizer, fn, sql=None):
    """`fn(send, publish, api, owner)`: 업로드 요청, 워커 한 번, 관리 API 클라이언트, 소유자 연결. `sql` 은 문서 조회의 SQL 을 담을 목록."""
    async def go():
        async with isolated_db() as db, role_pool(db, "rag_pipeline", max_size=3) as pipe_pool, role_pool(db, "rag_app") as app_pool:
            await _prepare_both(db.owner)
            await db.owner.execute("UPDATE user_account SET role = 'company_admin' WHERE user_id = $1", ADMIN_UID)
            contexts = {"admin": _ctx(ADMIN_UID, "COMPANY_ADMIN", "COMMON"), "admin_only": _ctx(ADMIN_UID, "ADMIN", "COMMON"),
                        "fin_mgr": _ctx(FIN, "DEPT_MANAGER", "FIN"), "hr_mgr": _ctx(HR, "DEPT_MANAGER", "HR")}
            store = MemoryOriginalStore()
            pipe, api = _make_pipe_app(pipe_pool, None, "raw", contexts, ADMIN_PUBLISHES), _make_app(app_pool)
            if sql is not None:
                spy = SqlSpy(pipe_pool, sql)
                pipe.state.lookup_doc, pipe.state.lookup_previous = ingestion.pg_lookup(spy), ingestion.pg_previous(spy)
            pipe.state.original_store = store
            api.dependency_overrides[get_auth_context] = pipe.dependency_overrides[get_auth_context]
            w = worker.Worker(pipe_pool, store, CountingEmbedder(), tokenizer)
            async with http(pipe) as pclient, http(api) as aclient:
                async def send(actor, text, **form):
                    return await pclient.post(UPLOAD, data=form, files={"file": ("a.md", text.encode(), "text/markdown")}, headers=_as(actor))

                async def publish():
                    await one(w, pipe_pool)
                return await fn(send, publish, aclient, db.owner)
    return asyncio.run(go())


async def head_of(owner, doc_id, version) -> dict:
    return split_header((await versions(owner, doc_id))[version]["raw_markdown"])[0]


def test_revision_keeps_chapter_pack_source_and_links(tokenizer):
    async def go(send, publish, api, owner):
        for doc_id, extra in (("IT-FIN-971", ""), ("IT-FIN-972", ""), ("IT-FIN-970", LINKED)):
            assert (await send("admin", doc(doc_id, extra=extra), mode="new")).status_code == 202
            await publish()

        async def links():
            return [tuple(r) for r in await owner.fetch(
                "SELECT relation_type, subject_key, object_key FROM knowledge_assertion WHERE source_doc_id = 'IT-FIN-970' AND is_active"
                " ORDER BY 1, 2, 3")]
        first, before = await head_of(owner, "IT-FIN-970", "v1.0"), await links()
        assert len(before) == 3

        # 시행일과 본문만 보냄
        res = await send("admin", "## 제1조\n고친 본문.\n", mode="new_version", doc_id="IT-FIN-970", effective_from="2026-12-10")
        assert res.status_code == 202, res.text
        await publish()
        second = await head_of(owner, "IT-FIN-970", "v1.1")
        assert {k: second[k] for k in KEPT} == {k: first[k] for k in KEPT} and str(second["effective_from"]) == "2026-12-10"
        assert await links() == before

        # 화면이 지금 보내는 칸을 모두 채움 + 출처를 빈 글자로: 보낸 값대로, 연결은 그대로
        res = await send("admin", "## 제1조\n또 고친 본문.\n", mode="new_version", doc_id="IT-FIN-970", title="새 제목",
                         doc_type="official_policy", source_tier="1", knowledge_pack="it_service", chapter_id="CH-01", chapter_name="새 장",
                         dept_owner="FIN", allowed_depts="FIN", security_level="B", effective_from="2026-12-11", source_org="", source_url="")
        assert res.status_code == 202, res.text
        await publish()
        third = await head_of(owner, "IT-FIN-970", "v1.2")
        assert (third["title"], third["chapter_id"], third["chapter_name"]) == ("새 제목", "CH-01", "새 장")
        assert third["source_org"] is None and third["source_url"] is None and await links() == before
        row = (await versions(owner, "IT-FIN-970"))["v1.2"]
        assert row["source_org"] is None and row["source_url"] is None
    scene(tokenizer, go)


def test_rejected_new_document_is_revised_from_its_latest_version(tokenizer):
    async def go(send, publish, api, owner):
        form = {"title": "인사 안내", "doc_type": "official_policy", "source_tier": "1", "knowledge_pack": "it_service",
                "chapter_id": "ch05", "chapter_name": "휴가", "dept_owner": "HR", "allowed_depts": "HR", "effective_from": "2026-12-01"}
        assert (await send("hr_mgr", "## 제1조\n첫 글.\n", mode="new", doc_id="IT-HR-970", **form)).status_code == 202
        await publish()
        vid = (await versions(owner, "IT-HR-970"))["v1.0"]["version_id"]
        rejected = await api.post(f"{DOCS}/IT-HR-970/versions/{vid}/reject", json={"reason": "다시 써 주세요"}, headers=_as("hr_mgr"))
        assert rejected.status_code == 200, rejected.text
        res = await send("hr_mgr", "## 제1조\n다듬은 글.\n", mode="new_version", doc_id="IT-HR-970", effective_from="2026-12-02")
        assert res.status_code == 202, res.text
        await publish()
        assert await owner.fetchval("SELECT current_version_id FROM document WHERE doc_id = 'IT-HR-970'") is None
        first, second = await head_of(owner, "IT-HR-970", "v1.0"), await head_of(owner, "IT-HR-970", "v1.1")
        assert {k: second[k] for k in KEPT} == {k: first[k] for k in KEPT}
    scene(tokenizer, go)


async def revise(send, publish, actor, doc_id, body, **form):
    """머리말 없는 글을 올리고 워커를 한 번 돌림."""
    res = await send(actor, f"## 제1조\n{body}\n", doc_id=doc_id, **{"mode": "new_version", **form})
    assert res.status_code == 202, res.text
    await publish()


async def reject(api, owner, doc_id, version):
    vid = (await versions(owner, doc_id))[version]["version_id"]
    res = await api.post(f"{DOCS}/{doc_id}/versions/{vid}/reject", json={"reason": "다시 써 주세요"}, headers=_as("hr_mgr"))
    assert res.status_code == 200, res.text


def test_revision_after_a_rollback_keeps_the_pack_of_the_document(tokenizer):
    """되돌리기는 업무 팩을 바꾸지 않으므로 되돌린 판의 머리말에는 옛 팩이 남아 있음."""
    async def go(send, publish, api, owner):
        await revise(send, publish, "admin", "IT-HR-972", "하나.", mode="new", title="팩 문서", effective_from="2026-01-01", **FORM)
        await revise(send, publish, "admin", "IT-HR-972", "둘.", effective_from="2026-02-01", knowledge_pack="ecommerce")
        current = str((await versions(owner, "IT-HR-972"))["v1.1"]["version_id"])
        res = await api.post(f"{DOCS}/IT-HR-972/rollback", json={"current_version_id": current}, headers=_as("admin"))
        assert res.status_code == 202, res.text
        await publish()
        await revise(send, publish, "admin", "IT-HR-972", "셋.", effective_from="2026-03-01")
        assert (await head_of(owner, "IT-HR-972", "v1.2"))["knowledge_pack"] == "ecommerce"
        assert await owner.fetchval("SELECT knowledge_pack FROM document WHERE doc_id = 'IT-HR-972'") == "ecommerce"
    scene(tokenizer, go)


def test_twice_rejected_new_document_keeps_the_values_of_its_latest_version(tokenizer):
    """한 번도 게시되지 않은 문서의 문서 행은 첫 판의 값에 머묾."""
    async def go(send, publish, api, owner):
        await revise(send, publish, "hr_mgr", "IT-HR-973", "하나.", mode="new", title="오타 재목", effective_from="2026-01-01", **FORM)
        await reject(api, owner, "IT-HR-973", "v1.0")
        await revise(send, publish, "hr_mgr", "IT-HR-973", "둘.", title="고친 제목", source_tier="2", knowledge_pack="ecommerce",
                     chapter_id="ch09", chapter_name="복지", effective_from="2026-01-01")
        await reject(api, owner, "IT-HR-973", "v1.1")
        await revise(send, publish, "hr_mgr", "IT-HR-973", "셋.", effective_from="2026-01-01")
        second, third = await head_of(owner, "IT-HR-973", "v1.1"), await head_of(owner, "IT-HR-973", "v1.2")
        assert third["title"] == "고친 제목" and {k: third[k] for k in KEPT} == {k: second[k] for k in KEPT}
    scene(tokenizer, go)


@pytest.mark.parametrize("state", ["rejected", "pending", "unpublished"])
def test_revision_takes_nothing_from_a_newer_version_that_was_never_published(tokenizer, state):
    """더 새 판이 반려 · 검수 대기여도 현행 판에서, 급히 내려 현행이 없으면 게시했던 판에서 이음."""
    async def go(send, publish, api, owner):
        await revise(send, publish, "admin", "IT-HR-974", "하나.", mode="new", title="게시한 제목", effective_from="2026-01-01", **FORM)
        await revise(send, publish, "hr_mgr", "IT-HR-974", "둘.", title="거절된 제목", source_tier="2", knowledge_pack="base",
                     chapter_id="ch99", chapter_name="거절된 장", effective_from="2026-02-01")
        if state != "pending":
            await reject(api, owner, "IT-HR-974", "v1.1")
        if state == "unpublished":
            res = await api.post(f"{DOCS}/IT-HR-974/unpublish", json={"reason": "잠깐 내림"}, headers=_as("admin"))
            assert res.status_code == 200, res.text
        await revise(send, publish, "admin", "IT-HR-974", "셋.", effective_from="2026-03-01")
        first, third = await head_of(owner, "IT-HR-974", "v1.0"), await head_of(owner, "IT-HR-974", "v1.2")
        assert (await versions(owner, "IT-HR-974"))["v1.2"]["version_status"] == "active"
        assert {k: third[k] for k in KEPT} == {k: first[k] for k in KEPT}
    scene(tokenizer, go)


def test_revision_after_an_access_change_takes_the_new_access_values(tokenizer):
    async def go(send, publish, api, owner):
        await revise(send, publish, "admin", "IT-HR-976", "하나.", mode="new", title="열람 문서", effective_from="2026-01-01", **FORM)
        res = await api.patch(f"{DOCS}/IT-HR-976/acl", json={"security_level": "B", "allowed_depts": ["HR", "FIN"], "reason": "넓힘"},
                              headers=_as("admin"))
        assert res.status_code == 200, res.text
        await revise(send, publish, "admin", "IT-HR-976", "둘.", effective_from="2026-02-01")
        assert sorted((await head_of(owner, "IT-HR-976", "v1.1"))["allowed_depts"]) == ["FIN", "HR"]
    scene(tokenizer, go)


async def post_ok(api, path, status, **body):
    res = await api.post(f"{DOCS}/{path}", json=body, headers=_as("admin"))
    assert res.status_code == status, res.text


@pytest.mark.parametrize("way, kept", [("rollback", "v1.0"), ("reactivate", "v1.0"), ("forgotten", "v1.1")])
def test_revision_of_a_withdrawn_document_follows_the_version_published_last(tokenizer, way, kept):
    """옛 판으로 되돌리거나 되살린 뒤 내린 문서는 번호가 더 큰 버린 판이 아니라 마지막으로 게시됐던 판에서 이음.
    작업 결과가 보관 기간이 지나 지워졌으면(`forgotten`) 번호가 가장 큰 판."""
    async def go(send, publish, api, owner):
        doc_id = "IT-HR-975"
        await revise(send, publish, "admin", doc_id, "하나.", mode="new", title="처음 제목", effective_from="2026-01-01", **FORM)
        await revise(send, publish, "admin", doc_id, "둘.", title="잘못 올린 제목", chapter_id="ch99", chapter_name="잘못 올린 장",
                     source_org="잘못 적은 기관", effective_from="2026-02-01")
        rows = await versions(owner, doc_id)
        if way == "reactivate":
            await post_ok(api, f"{doc_id}/unpublish", 200, reason="내림")
            await post_ok(api, f"{doc_id}/reactivate", 202, version_id=str(rows["v1.0"]["version_id"]), effective_to=None)
        else:
            await post_ok(api, f"{doc_id}/rollback", 202, current_version_id=str(rows["v1.1"]["version_id"]))
        await publish()
        await post_ok(api, f"{doc_id}/unpublish", 200, reason="내림")
        if way == "forgotten":
            await owner.execute("DELETE FROM pipeline_job_result WHERE doc_lineage_key = $1", doc_id)
        await revise(send, publish, "admin", doc_id, "셋.", effective_from="2026-03-01")
        before, after = await head_of(owner, doc_id, kept), await head_of(owner, doc_id, "v1.2")
        assert after["title"] == "처음 제목"
        assert [after[k] for k in ("chapter_id", "chapter_name", "source_org")] == [before[k] for k in ("chapter_id", "chapter_name", "source_org")]
    scene(tokenizer, go)


def test_hidden_and_missing_documents_answer_the_same_when_values_are_left_out(tokenizer):
    """응답 · 감사뿐 아니라 하는 일도 같음: 앞 판의 원문은 볼 수 있는 문서에서만 읽음(응답 시간으로도 드러나지 않게)."""
    sql = []

    async def go(send, publish, api, owner):
        assert (await send("admin", doc("IT-HR-971", dept="HR"), mode="new")).status_code == 202
        await publish()
        assert (await send("admin", doc("IT-LGL-971", dept="LGL", extra="security_level: A\n"), mode="new")).status_code == 202
        await publish()
        await owner.execute("UPDATE document SET security_level = 'A' WHERE doc_id = 'IT-LGL-971'")
        audit = "SELECT count(*) FROM auth_audit_log WHERE action = 'acl_denied'"
        denied, answers, queries = await owner.fetchval(audit), [], []
        for actor, doc_id in (("fin_mgr", "IT-HR-971"), ("fin_mgr", "IT-LGL-971"), ("fin_mgr", "IT-HR-999"),
                              ("admin_only", "IT-LGL-971"), ("admin_only", "IT-LGL-999")):
            sql.clear()
            res = await send(actor, "본문\n", mode="new_version", doc_id=doc_id, effective_from="2026-12-10")
            error = res.json()["error"]
            error.pop("trace_id")
            answers.append((res.status_code, error))
            queries.append(list(sql))
        assert answers[0][0] == 422 and all(a == answers[0] for a in answers)
        assert await owner.fetchval(audit) == denied
        assert len(queries[0]) == 1 and "raw_markdown" not in queries[0][0] and all(q == queries[0] for q in queries)
        sql.clear()
        assert (await send("admin", "본문\n", mode="new_version", doc_id="IT-HR-971", effective_from="2026-12-10")).status_code == 202
        assert len(sql) == 2 and "raw_markdown" in sql[1]
    scene(tokenizer, go, sql)
