"""머리말 없는 개정에서 화면이 보내지 않은 값: 앞 판의 값을 잇고, 볼 수 없는 문서는 없는 문서와 똑같이 답함.
실제 rag_pipeline 계정으로 업로드 접수 → 워커 게시까지. 원천 저장소와 임베딩은 가짜."""
import asyncio

import pytest
from fakes import real_tokenizer_path
from storage_fakes import MemoryOriginalStore
from test_api_documents_admin import ADMIN_UID, DOCS, _as, _ctx, _make_app
from test_api_rate_limits import FIN, HR, http, isolated_db, role_pool
from test_document_workflow_e2e import UPLOAD, _make_pipe_app, _prepare_both
from test_pipeline_management import one, versions
from test_pipeline_worker import CountingEmbedder, doc

from rag_pipeline import worker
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


def scene(tokenizer, fn):
    """`fn(send, publish, api, owner)`: 업로드 요청, 워커 한 번, 관리 API 클라이언트, 소유자 연결."""
    async def go():
        async with isolated_db() as db, role_pool(db, "rag_pipeline", max_size=3) as pipe_pool, role_pool(db, "rag_app") as app_pool:
            await _prepare_both(db.owner)
            contexts = {"admin": _ctx(ADMIN_UID, "ADMIN", "COMMON"), "fin_mgr": _ctx(FIN, "DEPT_MANAGER", "FIN"),
                        "hr_mgr": _ctx(HR, "DEPT_MANAGER", "HR")}
            store = MemoryOriginalStore()
            pipe, api = _make_pipe_app(pipe_pool, None, "raw", contexts), _make_app(app_pool)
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


def test_hidden_and_missing_documents_answer_the_same_when_values_are_left_out(tokenizer):
    async def go(send, publish, api, owner):
        assert (await send("admin", doc("IT-HR-971", dept="HR"), mode="new")).status_code == 202
        await publish()
        assert (await send("admin", doc("IT-LGL-971", dept="LGL", extra="security_level: A\n"), mode="new")).status_code == 202
        await publish()
        await owner.execute("UPDATE document SET security_level = 'A' WHERE doc_id = 'IT-LGL-971'")
        audit = "SELECT count(*) FROM auth_audit_log WHERE action = 'acl_denied'"
        denied, answers = await owner.fetchval(audit), []
        for actor, doc_id in (("fin_mgr", "IT-HR-971"), ("fin_mgr", "IT-LGL-971"), ("fin_mgr", "IT-HR-999"),
                              ("admin", "IT-LGL-971"), ("admin", "IT-LGL-999")):
            res = await send(actor, "본문\n", mode="new_version", doc_id=doc_id, effective_from="2026-12-10")
            error = res.json()["error"]
            error.pop("trace_id")
            answers.append((res.status_code, error))
        assert answers[0][0] == 422 and all(a == answers[0] for a in answers)
        assert await owner.fetchval(audit) == denied
    scene(tokenizer, go)
