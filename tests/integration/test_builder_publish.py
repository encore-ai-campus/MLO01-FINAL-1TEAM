"""사규 빌더의 발행을 실제 계정으로 끝까지(builder.md 5.2): 접수 · 감사 한 줄 · 게시와 승인 · 양식과의 연결."""
import asyncio
import json
import uuid

import pytest
from formats_common import FORM, check_number, site
from fakes import real_tokenizer_path
from test_ingest_reservation_recovery import rustfs

from rag_pipeline.reconcile import reconcile_reservations
from rag_pipeline.storage import OriginalStore, S3Storage
from rag_shared.embed_tokens import load_tokenizer

BODY = "## 제1조 (목적)\n{} 규정이다.\n"
RULE = FORM | {"doc_type": "official_policy"}
GUIDE = FORM | {"doc_type": "ojt_guide"}  # 일반 직원도 올릴 수 있음
TEMPLATE = {"title": "표준 취업규칙", "doc_type": "standard_template", "source_tier": "2", "dept_owner": "HR", "allowed_depts": "PUBLIC"}
PUBLISH = {"via": "builder", "figures_confirmed": "true", "source_doc_ids": ""}


@pytest.fixture(scope="module")
def tokenizer():
    return load_tokenizer(real_tokenizer_path())


@pytest.fixture
def on_site(tokenizer):
    def run(fn):
        async def go(s3, raw):
            async with site(s3, raw, tokenizer) as s:
                await fn(s)
                assert await s.advisory_locks() == 0
        with rustfs() as fixture:
            asyncio.run(go(*fixture))
    return run


async def published(s, text, actor="company_admin", **form) -> str:
    """올려 게시한 문서의 번호."""
    got = await s.accepted("글.md", BODY.format(text).encode(), actor, **form)
    await s.run()
    assert (await s.status(got["job_id"], actor))["status"] == "published"
    return got["doc_id"]


async def audits(s, *actions):
    rows = await s.owner.fetch("SELECT action, actor_user_id, detail_json::text AS detail FROM auth_audit_log WHERE action = ANY($1) ORDER BY created_at", list(actions))
    return [(r["action"], r["actor_user_id"], json.loads(r["detail"])) for r in rows]


async def replaced_by(s, template):
    return await s.owner.fetchval("SELECT replaced_by_doc_id FROM document WHERE doc_id = $1", template)


def test_publishing_leaves_one_line_and_links_the_template(on_site):
    async def go(s):
        template = await published(s, "표준", **TEMPLATE, effective_from="")
        before = len(await audits(s, "doc_upload"))
        doc_id = await published(s, "자사", **RULE, **PUBLISH | {"source_doc_ids": template, "replaces_doc_id": template}, reason="첫 제정")
        assert len(await audits(s, "doc_upload")) == before
        (_, actor, detail), = await audits(s, "builder_publish")
        assert actor == s.contexts["company_admin"].user_id
        assert {k: detail[k] for k in ("via", "source_origin", "doc_id", "source_doc_ids", "replaces_doc_id", "figures_confirmed", "reason")} == {
            "via": "builder", "source_origin": "builder", "doc_id": doc_id, "source_doc_ids": [template], "replaces_doc_id": template, "figures_confirmed": True, "reason": "첫 제정"}
        intake = await s.owner.fetchrow("SELECT via, source_type FROM document_intake WHERE doc_lineage_key = $1", doc_id)
        assert tuple(intake) == ("builder", "builder")
        v = await s.version(doc_id)
        assert v["source_origin"] == "builder" and f"replaces_doc_id: {template}" in v["raw_markdown"]
        await check_number(s.owner, OriginalStore(S3Storage(s.s3, s.raw)), template)
        assert await s.owner.fetchval("SELECT doc_type FROM document WHERE doc_id = $1", doc_id) == "official_policy"
        other = await s.version(template)
        assert other["source_origin"] == "pipeline" and "replaces_doc_id" not in other["raw_markdown"]
        assert await replaced_by(s, template) == doc_id
        # 관리 상세: 대신한 사규(FIN 만)를 볼 수 있는 사람에게만 번호
        assert (await s.call("GET", f"/{template}", "hr")).json()["replaced_by_doc_id"] is None
        await s.owner.execute("UPDATE document SET dept_owner = 'FIN' WHERE doc_id = $1", template)
        assert (await s.call("GET", f"/{template}", "fin")).json()["replaced_by_doc_id"] == doc_id
        await s.owner.execute("UPDATE document SET current_version_id = NULL WHERE doc_id = $1", doc_id)  # 내려간 사규는 없는 것처럼
        assert (await s.call("GET", f"/{template}", "fin")).json()["replaced_by_doc_id"] is None
        assert await replaced_by(s, template) == doc_id
    on_site(go)


def test_the_link_waits_for_the_approval(on_site):
    async def go(s):
        template = await published(s, "표준", **TEMPLATE, effective_from="")
        got = await s.accepted("글.md", BODY.format("자사").encode(), "fin", **RULE, **PUBLISH | {"replaces_doc_id": template})
        assert await s.owner.fetchval("SELECT restore_payload ? 'uploader_view' FROM pipeline_job")  # 부딪치는 규정을 찾을 때 봄
        await s.run()
        assert (await s.status(got["job_id"], "fin"))["status"] == "pending_review" and await replaced_by(s, template) is None
        v = await s.version(got["doc_id"])
        res = await s.call("POST", f"/{got['doc_id']}/versions/{v['version_id']}/approve", "admin", json={})
        assert res.status_code == 202, res.text
        await s.run()
        v = await s.version(got["doc_id"])
        assert (v["version_status"], v["source_origin"]) == ("active", "builder") and await replaced_by(s, template) == got["doc_id"]
    on_site(go)


def test_two_rules_for_one_template(on_site):
    """접수할 때는 둘 다 비어 있었음. 먼저 게시된 것이 이어지고, 나중 것은 게시만 됨. 그다음부터는 409."""
    async def go(s):
        template = await published(s, "표준", **TEMPLATE, effective_from="")
        link = PUBLISH | {"replaces_doc_id": template}
        got = [await s.accepted("글.md", BODY.format(n).encode(), "company_admin", **RULE, **link) for n in ("첫", "둘째")]
        await s.run(2)
        assert [(await s.status(g["job_id"], "company_admin"))["status"] for g in got] == ["published", "published"]
        assert await replaced_by(s, template) == got[0]["doc_id"]
        assert [(await s.status(g["job_id"], "company_admin"))["warnings"] for g in got] == [[], ["WARN:REPLACES_TAKEN"]]  # 앞의 사규를 볼 수 있는 사람에게만
        res = await s.upload("글.md", BODY.format("셋째").encode(), "admin", **RULE, **link)
        assert res.status_code == 409, res.text
        # 대신한 사규의 새 판은 됨. 양식만 더해 같은 글을 올려도 새 판(판의 머리말에 남아야 게시할 때 이어짐)
        more = [await published(s, f"표준 {n}", **TEMPLATE, effective_from="") for n in range(2)]
        ends = []
        for name in (more[0], more[0], more[1]):
            again = await s.accepted("글.md", BODY.format("첫").encode(), "company_admin", mode="new_version", doc_id=got[0]["doc_id"], effective_from=RULE["effective_from"],
                                     **PUBLISH | {"replaces_doc_id": name})
            await s.run()
            ends.append((await s.result(again["job_id"]))["result_code"])
        assert ends == [None, "SKIP:UNCHANGED", None] and [await replaced_by(s, name) for name in more] == [got[0]["doc_id"]] * 2
    on_site(go)


def test_a_publication_cut_off_before_the_receipt_is_still_a_publication(on_site, monkeypatch):
    """확정 직전에 앱이 죽음 → 5분 대조가 확정: 감사는 builder_publish 한 줄이고 상세도 끊기지 않은 발행과 같음. 판은 빌더의 것, 양식도 이어짐."""
    async def go(s):
        template, whole_template = [await published(s, name, **TEMPLATE, effective_from="") for name in ("표준", "표준 둘")]
        whole = await published(s, "먼저", **RULE, **PUBLISH | {"source_doc_ids": whole_template, "replaces_doc_id": whole_template})
        from rag_pipeline.intake_store import PgIntake

        async def dies(*args, **kw):
            raise RuntimeError("앱이 죽음")
        with monkeypatch.context() as m:
            m.setattr(PgIntake, "record_intake", dies)
            with pytest.raises(RuntimeError, match="앱이 죽음"):
                await s.upload("글.md", BODY.format("자사").encode(), "company_admin", **RULE, **PUBLISH | {"source_doc_ids": template, "replaces_doc_id": template},
                               reason="적으면 안 되는 사유")
        kept = await s.owner.fetchval("SELECT restore_payload::text FROM pipeline_job")
        assert "사유" not in kept and str(s.contexts["company_admin"].user_id) not in kept
        await s.owner.execute("UPDATE pipeline_job SET created_at = now() - interval '1 hour', reservation_put_started_at = now() - interval '1 hour'")
        await reconcile_reservations(s.pipe_pool, OriginalStore(S3Storage(s.s3, s.raw)))
        (_, _, expected), (_, actor, detail) = await audits(s, "builder_publish")
        assert actor == s.contexts["company_admin"].user_id and (detail["via"], detail["source_origin"]) == ("reconcile", "builder")
        own = {"via", "reason", "doc_id", "intake_id", "object_key", "object_version", "sha256", "trace_id"}  # 발행마다 다른 칸. 사유 글은 작업에 남기지 않음
        assert set(detail) - set(expected) == {"reconcile_trace_id"} and set(expected) <= set(detail)
        assert {k: v for k, v in detail.items() if k not in own | {"reconcile_trace_id"}} == {
            k: v for k, v in expected.items() if k not in own} | {"source_doc_ids": [template], "replaces_doc_id": template}
        assert whole == expected["doc_id"] and detail["figures_confirmed"] is True
        await s.run()
        v = await s.version(detail["doc_id"])
        assert v["source_origin"] == "builder" and await replaced_by(s, template) == detail["doc_id"]
    on_site(go)


def test_a_failed_publication_keeps_its_line(on_site):
    async def go(s):
        got = await s.accepted("글.md", b"<!-- only a note -->\n", "admin", **RULE, **PUBLISH)
        await s.run()
        assert (await s.result(got["job_id"]))["result_code"] == "DATA:EMPTY_BODY" and len(await audits(s, "builder_publish")) == 1
    on_site(go)


def test_sources_are_judged_from_the_database(on_site):
    """승인 전 초안은 그 부서 사람에게도 없는 문서, 못 보는 문서도 같은 404. 넓게 여는 사규는 422."""
    async def go(s):
        seen, hidden = await published(s, "재무", **RULE), await published(s, "인사", **RULE | {"dept_owner": "HR", "allowed_depts": "HR"})
        draft = await s.accepted("글.md", BODY.format("초안").encode(), "emp", **GUIDE)
        await s.run()
        answers = []
        for name in (draft["doc_id"], hidden, "IT-FIN-999"):
            res = await s.upload("글.md", BODY.format("새").encode(), "emp", **GUIDE, **PUBLISH | {"source_doc_ids": name})
            answers.append((res.status_code, res.json()["error"]["message"]))
        assert answers == [(404, "근거로 고른 문서를 찾을 수 없습니다.")] * 3
        assert [(d["doc_id"], d["reason"]) for _, _, d in await audits(s, "acl_denied")] == [
            (draft["doc_id"], "not_found"), (hidden, "dept_forbidden"), ("IT-FIN-999", "not_found")]
        res = await s.upload("글.md", BODY.format("새").encode(), "admin", **RULE | {"allowed_depts": "FIN,HR"}, **PUBLISH | {"source_doc_ids": seen})
        assert (res.status_code, res.json()["error"]["issues"]) == (422, [f"SCOPE_WIDER_THAN_SOURCE:{seen}"])
        assert await s.owner.fetchval("SELECT count(*) FROM pipeline_job") == 0 and uuid.UUID(draft["job_id"])
    on_site(go)


def test_a_rule_that_the_publisher_may_not_see_is_not_told(on_site):
    async def go(s):
        template = await published(s, "표준", **TEMPLATE, effective_from="")
        await published(s, "인사만", **RULE | {"dept_owner": "HR", "allowed_depts": "HR"}, **PUBLISH | {"replaces_doc_id": template})
        got = await s.accepted("글.md", BODY.format("재무").encode(), "fin", **RULE, **PUBLISH | {"replaces_doc_id": template})
        await s.run()
        v = await s.version(got["doc_id"])
        assert (await s.call("POST", f"/{got['doc_id']}/versions/{v['version_id']}/approve", "admin", json={})).status_code == 202
        await s.run()
        mine = await s.status(got["job_id"], "fin")
        assert (mine["status"], mine["warnings"]) == ("published", []) and "replaces_doc_id" not in mine
        await s.owner.execute("UPDATE document SET allowed_depts = '{HR,FIN}' WHERE dept_owner = 'HR' AND doc_type = 'official_policy'")
        assert (await s.status(got["job_id"], "fin"))["warnings"] == ["WARN:REPLACES_TAKEN"]
    on_site(go)


def test_a_template_does_not_replace_a_template(on_site):
    async def go(s):
        first = await published(s, "표준 A", **TEMPLATE, effective_from="")
        res = await s.upload("글.md", BODY.format("표준 B").encode(), "admin", **TEMPLATE, **PUBLISH | {"replaces_doc_id": first})
        assert (res.status_code, res.json()["error"]["issues"]) == (422, ["DATA:INVALID_VALUE:replaces_doc_id"])
        assert await replaced_by(s, first) is None
    on_site(go)
