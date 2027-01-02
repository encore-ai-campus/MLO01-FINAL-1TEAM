"""반려된 판을 올린 파일 그대로 받기: 누가 받는지는 바뀐 글 받기와 똑같고, 받을 때마다 감사 한 줄. 이름과 번호는 지어낸 것."""
import json
import uuid

import pytest
from engine_server import ask_now
from formats_common import FILES
from openapi_check import check
from test_api_documents_admin import _as, _ctx
from test_upload_convert import on_site, tokenizer  # noqa: F401 (고정물)
from test_upload_markdown import approve, audited, converted, markdown, reject

from old_workflow_policy import DEFAULT_WORKFLOW_POLICY, read_old
from rag_pipeline import ingestion, version_original
from rag_pipeline.server_check import ORIGINAL
from rag_pipeline.storage import StorageTransientError
from rag_shared.errors import ApiError
from rag_shared.server_state import Probe, ServerStates

TEXT = "## 제1조 (연락)\n담당은 010-2345-6789 이다.\n"


async def original(s, doc_id, version, actor="fin"):
    res = await s.uploads.get(f"/admin/v1/ingestion/uploads/{doc_id}/versions/{version['version_id']}/original", headers=_as(actor))
    check(s.apps[0], res)
    return res


async def turned_down(s, name="pdf", actor="fin", **form):
    doc_id, version = await converted(s, name, actor, **form)
    await reject(s, doc_id, version)
    return doc_id, version


@pytest.mark.parametrize("name", FILES)
def test_the_uploader_gets_the_very_file_that_was_sent(on_site, name):  # noqa: F811
    async def go(s):
        doc_id, version = await converted(s, name)
        waiting = await original(s, doc_id, version)
        assert (waiting.status_code, waiting.json()["error"]["code"]) == (409, "REVIEW_VERSION_CHANGED")  # 검수 대기 판은 아님
        await reject(s, doc_id, version)
        got = await original(s, doc_id, version)
        assert got.status_code == 200 and got.content == FILES[name] and "5678" not in (await markdown(s, doc_id, version)).text
        assert {k: got.headers[k] for k in ("content-type", "cache-control", "x-content-type-options", "content-disposition")} == {
            "content-type": "application/octet-stream", "cache-control": "private, no-store", "x-content-type-options": "nosniff",
            "content-disposition": f'attachment; filename="{doc_id}_v1.0.{name}"'}
        [seen] = [d for d in await audited(s, "doc_view") if d["via"] == "version_original"]
        assert seen == {"doc_id": doc_id, "version_id": str(version["version_id"]), "doc_version": "v1.0", "security_level": "B", "via": "version_original",
                        "other_dept": False, "trace_id": seen["trace_id"]}
        who = await s.owner.fetchrow("SELECT actor_user_id, target_user_id FROM auth_audit_log WHERE detail_json->>'via' = 'version_original'")
        assert tuple(who) == (s.contexts["fin"].user_id, None)
    on_site(go)


def test_markdown_comes_back_as_it_was_stored(on_site):  # noqa: F811
    """바뀐 글 받기는 Markdown 으로 올린 판을 주지 않음. 번호가 보이는 글을 고쳐 그대로 다시 올릴 수 있음."""
    async def go(s):
        doc_id, version = await turned_down(s, "md", data=TEXT.encode())
        assert (await markdown(s, doc_id, version)).status_code == 404
        got = await original(s, doc_id, version)
        assert got.status_code == 200 and got.headers["content-type"] == "text/markdown; charset=utf-8" and got.text.startswith("---\n") and got.text.endswith(TEXT)
        fixed = got.text.replace("010-2345-6789", "재무팀")
        assert (await s.upload("고침.md", fixed.encode(), mode="new_version", doc_id=doc_id)).status_code == 202
    on_site(go)


def test_the_same_people_get_it_as_the_converted_text(on_site):  # noqa: F811
    """올린 사람 · 검수자 · 다른 부서 · 신입 · 부서를 옮긴 사람 · 소속 밖 A급. 답과 감사가 바뀐 글 받기와 같음."""
    async def go(s):
        s.contexts["new"] = _ctx(uuid.uuid4(), "NEW_HIRE", "FIN")
        await s.owner.execute("INSERT INTO user_account (user_id, login_id, name, dept_code, role, status) VALUES ($1, 'orig_new', '신입', 'FIN', 'new_hire', 'active')", s.contexts["new"].user_id)
        doc_id, version = await turned_down(s, actor="emp", doc_type="ojt_guide")

        async def both(*actors):
            answers = []
            for who in actors:
                first, second = await original(s, doc_id, version, who), await markdown(s, doc_id, version, who)
                assert first.status_code == second.status_code and (first.status_code == 200 or first.json()["error"]["code"] == second.json()["error"]["code"]), who
                answers.append(first.status_code)
            return answers
        assert await both("emp", "fin", "admin", "company_admin", "hr", "new") == [200, 200, 200, 200, 404, 404]
        s.contexts["emp"] = s.contexts["emp"].model_copy(update={"dept_code": "HR"})  # 부서를 옮긴 올린 사람
        assert await both("emp") == [404]
        await s.owner.execute("UPDATE document SET security_level = 'A' WHERE doc_id = $1", doc_id)
        assert await both("admin", "fin", "emp", "company_admin") == [404, 200, 404, 200]
        policy = DEFAULT_WORKFLOW_POLICY.model_dump(mode="json")
        policy["review"]["roles"].pop("DEPT_MANAGER")
        for app in s.apps:  # 검수 규칙이 빠지면 관리 규칙으로 보이기만 함
            app.state.upload_review_policy = read_old(policy)
        assert await both("fin") == [403]
        told = {via: [(d["actor_role"], d["reason"], d["doc_id"]) for d in await audited(s, "acl_denied") if d["via"] == via] for via in ("version_original", "version_markdown")}
        assert told["version_original"] == told["version_markdown"] and [reason for _, reason, _ in told["version_original"]] == [
            "dept_forbidden", "dept_forbidden", "grade_a_denied", "grade_a_denied"]
        seen = [(d["via"], d["security_level"], d["other_dept"]) for d in await audited(s, "doc_view")]
        assert [d[1:] for d in seen if d[0] == "version_original"] == [d[1:] for d in seen if d[0] == "version_markdown"] and len(seen) == 12
    on_site(go)



def test_a_department_opened_for_a_time_opens_neither(on_site):  # noqa: F811
    """한시로 열린 부서는 읽기(검색 · 원문 · 답변)에만 들음(23차 121줄). 고쳐 다시 올리라고 주는 두 파일은 올리기와 같이 그 부서를 보지 않음."""
    async def go(s):
        doc_id, version = await turned_down(s, actor="emp", doc_type="ojt_guide")
        s.contexts["emp"] = s.contexts["emp"].model_copy(update={"dept_code": "HR", "granted_depts": ["FIN"]})  # 두 앱 모두 한시 열람을 안다고 치고
        assert [(await original(s, doc_id, version, "emp")).status_code, (await markdown(s, doc_id, version, "emp")).status_code] == [404, 404]
    on_site(go)


def test_other_versions_and_lost_originals_are_not_given(on_site, monkeypatch):  # noqa: F811
    async def go(s):
        doc_id, version = await turned_down(s)
        assert [(await original(s, *asked)).status_code for asked in ((doc_id, {"version_id": uuid.uuid4()}), ("IT-FIN-999", version), ("..%00", version))] == [404, 404, 404]
        receipt = "UPDATE document_intake SET original_gone_at = {} WHERE doc_lineage_key = $1"
        await s.owner.execute(receipt.format("now()"), doc_id)  # 저장소에서 없어졌다고 적은 것
        assert (await original(s, doc_id, version)).status_code == 404
        await s.owner.execute(receipt.format("NULL"), doc_id)

        def broken(*args):
            raise StorageTransientError("busy")
        with monkeypatch.context() as patch:
            patch.setattr(s.apps[0].state.original_store, "read_version", broken)
            busy = await original(s, doc_id, version)
        assert (busy.status_code, busy.json()["error"]["code"]) == (503, "SERVICE_UNAVAILABLE")
        stored = await s.owner.fetchval("SELECT object_version_id FROM document_intake WHERE doc_lineage_key = $1", doc_id)
        s.s3.delete_object(Bucket=s.raw, Key=f"{doc_id}.md", VersionId=stored)  # 적히지 않고 없어진 것
        assert (await original(s, doc_id, version)).status_code == 404
        await s.owner.execute("UPDATE document_version SET pii_purged_at = now() WHERE version_id = $1", version["version_id"])  # 퇴사자 폐기
        assert (await original(s, doc_id, version)).status_code == 404
        published, first = await converted(s, "docx")
        await approve(s, published, first)
        assert (await original(s, published, first)).status_code == 409  # 게시된 판
        assert await audited(s, "doc_view") == [] == await audited(s, "acl_denied")
    on_site(go)


def test_a_store_known_to_be_dead_is_not_waited_for(on_site, monkeypatch):  # noqa: F811
    """볼 수 없는 사람의 404 와 감사, 반려가 아닌 판의 409 는 저장소와 상관없이 전과 같음."""
    async def go(s):
        waiting = await converted(s, "docx")
        doc_id, version = await turned_down(s)
        dead, reads = True, []

        async def answers():
            if dead:
                raise ConnectionRefusedError
        s.apps[0].state.servers = states = ServerStates()
        states.add(ORIGINAL, Probe(answers))
        await ask_now(states[ORIGINAL])
        read = s.apps[0].state.original_store.read_version
        monkeypatch.setattr(s.apps[0].state.original_store, "read_version", lambda *args: reads.append(args) or read(*args))
        assert [(await original(s, *asked)).status_code for asked in ((doc_id, version), (doc_id, version, "hr"), waiting)] == [503, 404, 409]
        assert (await s.upload("새 문서.md", TEXT.encode())).status_code == 503
        assert reads == [] == await audited(s, "doc_view") and [d["reason"] for d in await audited(s, "acl_denied")] == ["dept_forbidden"]
        dead = False
        await ask_now(states[ORIGINAL])
        assert (await original(s, doc_id, version)).status_code == 200 and len(reads) == 1
    on_site(go)


def test_it_shares_the_call_limit_of_the_document_view(on_site, monkeypatch):  # noqa: F811
    async def go(s):
        doc_id, version = await turned_down(s)
        used = []

        async def spent(request, ctx, feature, trace_id):
            used.append(feature)
            raise ApiError(429, "RATE_LIMITED", "호출 한도를 넘었습니다.", headers={"Retry-After": "7"})
        monkeypatch.setattr(ingestion, "enforce", spent)
        assert (await original(s, doc_id, version)).status_code == 429 and used == ["document"] and await audited(s, "doc_view") == []
    on_site(go)


def test_the_database_takes_only_this_view_from_the_pipeline(on_site):  # noqa: F811
    async def go(s):
        insert = "INSERT INTO auth_audit_log (action, actor_user_id, detail_json) VALUES ($1, $2, $3::jsonb)"
        good, person = {"doc_id": "D", "via": version_original.VIA}, s.contexts["fin"].user_id
        async with s.pipe_pool.acquire() as conn:
            await conn.execute(insert, "doc_view", person, json.dumps(good))
            for actor, detail in ((None, good), (person, good | {"via": "current"}), (person, {"via": version_original.VIA}), (person, {})):
                with pytest.raises(Exception, match="rag_pipeline can only write"):
                    await conn.execute(insert, "doc_view", actor, json.dumps(detail))
    on_site(go)
