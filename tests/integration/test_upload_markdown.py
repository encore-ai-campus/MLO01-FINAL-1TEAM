"""올리기 → 검수 대기 → 바뀐 글 받기 → 고쳐 다시 올리기 → 승인 → 검색. 받은 글을 그대로 올렸을 때 서버가 넣은 값 때문에 거부되지 않아야 함."""
import asyncio
import json
import re
import uuid

import pytest
from fakes import TUNING, real_tokenizer_path, settings_snapshot
from formats_common import FILES, FIRST, FORM, SECOND, site
from integration_common import FakeEmbedder
from test_ingest_reservation_recovery import rustfs

from readers import default_reader
from rag_api.adapters.rest import version_markdown
from rag_api.contracts.common import ApiError
from rag_api.audit.later import drain
from rag_api.knowledge_engine.pg_backend import build_pg_search
from rag_api.knowledge_engine.types import RetrievalQuery
from rag_shared.current_version import today_kst
from rag_shared.embed_tokens import load_tokenizer
from rag_shared.policy.protection import Gate
from rag_shared.version_header import parse_source
from old_workflow_policy import DEFAULT_WORKFLOW_POLICY, read_old

FIXED = SECOND.replace("14일", "10일")


@pytest.fixture(scope="module")
def tokenizer():
    return load_tokenizer(real_tokenizer_path())


@pytest.fixture
def on_site(tokenizer):
    def run(fn):
        async def go(s3, raw):
            async with site(s3, raw, tokenizer) as s:
                await fn(s)
        with rustfs() as fixture:
            asyncio.run(go(*fixture))
    return run


async def converted(s, name="pdf", actor="fin", data=None, **form):
    """검수 대기로 들어간 (문서 ID, 판)."""
    job = await s.accepted(f"규정.{name}", FILES[name] if data is None else data, actor, **form)
    await s.run()
    return job["doc_id"], await s.version(job["doc_id"])


async def markdown(s, doc_id, version, actor="fin"):
    return await s.call("GET", f"/{doc_id}/versions/{version['version_id']}/markdown", actor)


async def reject(s, doc_id, version):
    assert (await s.call("POST", f"/{doc_id}/versions/{version['version_id']}/reject", json={"reason": "기한이 틀림"})).status_code == 200


async def approve(s, doc_id, version):
    res = await s.call("POST", f"/{doc_id}/versions/{version['version_id']}/approve", json={})
    assert res.status_code == 202, res.text
    await s.run()


async def audited(s, action):
    await drain()
    return [json.loads(r["d"]) for r in await s.owner.fetch("SELECT detail_json::text AS d FROM auth_audit_log WHERE action = $1 ORDER BY created_at", action)]


FULL = {"effective_to": "2027-11-30", "source_org": "한국 '여비' 연구원", "source_url": "https://example.test/a?b=1#c", "chapter_id": "ch03", "chapter_name": "복리: 후생 #2"}


@pytest.mark.parametrize("name", FILES)
@pytest.mark.parametrize("form", [{}, FULL], ids=["required", "every_field"])
def test_a_rejected_new_document_is_fixed_and_comes_back_as_an_answer(on_site, name, form):
    async def go(s):
        doc_id, first = await converted(s, name, **form)
        got = await markdown(s, doc_id, first)
        assert got.headers["content-type"] == "text/markdown; charset=utf-8" and got.headers["cache-control"] == "private, no-store"
        assert got.headers["content-disposition"] == f'attachment; filename="{doc_id}_v1.0.md"'
        meta, body = parse_source(got.text)
        sent = {k: v for k, v in (FORM | form).items() if k not in ("source_tier", "allowed_depts")}
        assert {k: meta[k] for k in sent} == sent and (meta["source_tier"], meta["allowed_depts"], meta["security_level"]) == (1, ["FIN"], "B")
        assert not {"source_format", "review_reason", "classification_method", "confidence_score", "doc_version"} & set(meta) and "null" not in got.text
        assert FIRST in body and SECOND in body

        await reject(s, doc_id, first)
        again = await markdown(s, doc_id, first)  # 반려된 뒤에도 받을 수 있음. 걸린 연락처만 `●`
        assert again.status_code == 200 and len(again.text) == len(got.text) and "5678" in got.text and "5678" not in again.text
        assert {now for was, now in zip(got.text, again.text) if was != now} == {"●"}
        res = await s.upload("고침.md", again.text.replace(SECOND, FIXED).encode(), mode="new_version", doc_id=doc_id)
        assert (res.status_code, res.json().get("warnings")) == (202, []), res.text
        await s.run()
        second = await s.version(doc_id)
        assert (second["doc_version"], second["version_status"], second["source_format"], second["convert_warnings"]) == ("v1.1", "pending_review", "md", [])
        assert (second["effective_from"], second["effective_to"], second["source_org"], second["source_url"]) == (
            first["effective_from"], first["effective_to"], first["source_org"], first["source_url"])
        await approve(s, doc_id, second)
        engine = build_pg_search(s.apps[1].state.pool, FakeEmbedder(), s.apps[1].state.cfg, waits=False).engine
        found = await engine.retrieve(RetrievalQuery("출장비 정산 기한", gate=Gate.READ, tuning=TUNING), default_reader(s.contexts["fin"]), today=today_kst())
        assert any(c.doc.doc_id == doc_id and "제2조" in c.section_path and FIXED in c.content for c in found.chunks), found.chunks
        view = {"version_id": str(first["version_id"]), "doc_version": "v1.0", "doc_id": doc_id, "security_level": "B", "via": "version_markdown", "other_dept": False}
        assert [{k: d[k] for k in view} for d in await audited(s, "doc_view")] == [view, view]
    on_site(go)


def test_a_revision_goes_back_with_or_without_the_header(on_site):
    """현행이 있는 문서의 개정: 받은 글 그대로, 그리고 머리말을 떼고 화면 입력으로."""
    async def go(s):
        doc_id, first = await converted(s, "docx")
        await approve(s, doc_id, first)
        job = await s.accepted("개정.pdf", FILES["pdf"], mode="new_version", doc_id=doc_id, title="여비 규정(개정)", effective_from="2027-01-01")
        await s.run()
        pending = await s.version(doc_id)
        assert (await s.status(job["job_id"]))["status"] == "pending_review" and pending["source_format"] == "pdf"
        text = (await markdown(s, doc_id, pending)).text
        assert parse_source(text)[0]["title"] == "여비 규정(개정)"
        busy = await s.upload("a.md", text.encode(), mode="new_version", doc_id=doc_id)
        assert busy.status_code == 409  # 검수 대기 판이 있는 동안은 지금 규칙대로
        await reject(s, doc_id, pending)
        assert (await s.upload("a.md", text.replace(SECOND, FIXED).encode(), mode="new_version", doc_id=doc_id)).status_code == 202
        await s.run()
        third = await s.version(doc_id)
        assert (third["doc_version"], third["version_status"]) == ("v1.2", "pending_review")
        await reject(s, doc_id, third)
        body = text.split("\n---\n", 1)[1]
        res = await s.upload("b.md", body.encode(), mode="new_version", doc_id=doc_id, effective_from="2027-02-01")
        assert res.status_code == 202, res.text
        await s.run()
        fourth = await s.version(doc_id)
        assert fourth["version_status"] == "pending_review" and FIRST in fourth["raw_markdown"]
        await approve(s, doc_id, fourth)
        assert await s.owner.fetchval("SELECT current_version_id FROM document WHERE doc_id = $1", doc_id) == fourth["version_id"]
        assert (await markdown(s, doc_id, first)).status_code == 409  # 게시됐던 판은 원문 보기로 봄
    on_site(go)


def test_the_scope_of_the_document_now_is_used_not_the_one_at_the_upload(on_site):
    """열람 값이 바뀐 뒤 받은 글도 그대로 올라감(판 머리말의 옛 열람 값이면 `DATA:ACL_CHANGED`)."""
    async def go(s):
        doc_id, first = await converted(s)
        await reject(s, doc_id, first)
        await s.owner.execute("UPDATE document SET allowed_depts = '{FIN,HR}', security_level = 'B' WHERE doc_id = $1", doc_id)
        text = (await markdown(s, doc_id, first)).text
        assert parse_source(text)[0]["allowed_depts"] == ["FIN", "HR"]
        assert (await s.upload("a.md", text.encode(), mode="new_version", doc_id=doc_id)).status_code == 202
    on_site(go)


def test_only_the_uploader_and_reviewers_who_may_read_it_now(on_site):
    async def go(s):
        doc_id, version = await converted(s, actor="emp", doc_type="ojt_guide")
        assert [(await markdown(s, doc_id, version, who)).status_code for who in ("emp", "fin", "admin", "hr")] == [200, 200, 200, 404]
        assert [(d["actor_role"], d["reason"]) for d in await audited(s, "acl_denied")] == [("dept_manager", "dept_forbidden")]  # 관계없는 사람도 볼 수 없는 문서면 남음
        # 다른 부서로 옮긴 올린 사람
        s.contexts["emp"] = s.contexts["emp"].model_copy(update={"dept_code": "HR"})
        assert (await markdown(s, doc_id, version, "emp")).status_code == 404
        # 소속 밖 A급: 관리자도
        s.contexts["admin"] = s.contexts["admin"].model_copy(update={"dept_code": "HR"})
        await s.owner.execute("UPDATE document SET security_level = 'A' WHERE doc_id = $1", doc_id)
        assert [(await markdown(s, doc_id, version, who)).status_code for who in ("admin", "fin", "emp")] == [404, 200, 404]
        denied = (await audited(s, "acl_denied"))[1:]
        assert [(d["actor_role"], d["reason"], d["via"]) for d in denied] == [
            ("employee", "dept_forbidden", "version_markdown"), ("admin", "grade_a_denied", "version_markdown"), ("employee", "grade_a_denied", "version_markdown")]
        assert len(await audited(s, "doc_view")) == 4
    on_site(go)


def test_a_reviewer_is_held_to_the_review_policy_and_the_uploader_is_not(on_site):
    async def go(s):
        doc_id, version = await converted(s)
        policy = DEFAULT_WORKFLOW_POLICY.model_dump(mode="json")
        policy["review"]["roles"].pop("ADMIN")
        s.apps[1].state.upload_review_policy = read_old(policy)
        assert [(await markdown(s, doc_id, version, who)).status_code for who in ("admin", "fin")] == [403, 200]
    on_site(go)


def test_it_shares_the_call_limit_of_the_document_view(on_site, monkeypatch):
    async def go(s):
        doc_id, version = await converted(s)
        used = []

        async def spent(request, ctx, feature, trace_id):
            used.append(feature)
            raise ApiError(429, "RATE_LIMITED", "호출 한도를 넘었습니다.", headers={"Retry-After": "7"})
        monkeypatch.setattr(version_markdown.rate_limits, "enforce", spent)
        assert (await markdown(s, doc_id, version)).status_code == 429 and used == ["document"]
        assert await audited(s, "doc_view") == []
    on_site(go)


def test_other_versions_are_not_given(on_site):
    async def go(s):
        doc_id, version = await converted(s)
        await s.owner.execute("UPDATE document_version SET pii_purged_at = now() WHERE version_id = $1", version["version_id"])
        assert (await markdown(s, doc_id, version)).status_code == 404  # 퇴사자 폐기
        md = await s.accepted("a.md", "## 제1조 (목적)\n글로 올린 규정이다.\n".encode(), title="글 규정")
        await s.run()
        assert (await markdown(s, md["doc_id"], await s.version(md["doc_id"]))).status_code == 404  # 바꾼 판이 아님
        assert (await markdown(s, doc_id, {"version_id": uuid.uuid4()})).status_code == 404
        assert (await markdown(s, "IT-FIN-999", version)).status_code == 404
        assert await audited(s, "doc_view") == []
    on_site(go)


def test_a_department_with_an_underscore_gets_a_number_that_takes_revisions(on_site):
    """서버가 매긴 번호로 새 판을 올려 게시까지. 앞뒤 단계와 서식에도 같은 모양의 번호를 씀."""
    async def go(s):
        await s.owner.execute("INSERT INTO department (dept_code, default_name, layer_group, ad_group_name) VALUES ('CS_OPS', '고객 운영', 'common', 'grp_cs_ops')")
        s.apps[0].state.settings_snapshot = settings_snapshot(departments={"CS_OPS": True})
        s.contexts["ops"] = s.contexts["fin"].model_copy(update={"dept_code": "CS_OPS"})
        doc_id, first = await converted(s, "docx", "ops", dept_owner="CS_OPS", allowed_depts="CS_OPS")
        assert doc_id == "IT-CS_OPS-001"
        text = (await markdown(s, doc_id, first, "ops")).text.replace(SECOND, FIXED)
        await approve(s, doc_id, first)
        text = re.sub(r"(?m)^effective_from:.*$", f"effective_from: 2026-12-10\nstep_next: [{doc_id}]\nrequired_form_id: STD-CS_OPS-001", text, count=1)
        assert "required_form_id" in text
        res = await s.upload("고침.md", text.encode(), "ops", mode="new_version", doc_id=doc_id)
        assert res.status_code == 202, res.text
        await s.run()
        second = await s.version(doc_id)
        if second["version_status"] == "pending_review":
            await approve(s, doc_id, second)
            second = await s.version(doc_id)
        assert (second["doc_version"], second["version_status"]) == ("v1.1", "active")
    on_site(go)
