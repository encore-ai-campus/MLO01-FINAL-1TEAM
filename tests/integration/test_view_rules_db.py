"""회사가 정한 문서 보기 규칙의 SQL 이 실제 DB 에서 규칙의 문장(`view_rules.may_view`)과 같은 문서를 고르는지, 번호를 먼저 읽는 찾기가 같은 답을 내는지."""
import asyncio
import json
import random

import pytest
from fakes import TUNING, tuned
from integration_common import FakeEmbedder
from readers import default_reader
from test_api_documents_admin import _insert_doc
from test_api_rate_limits import isolated_db
from test_retrieve import REQUESTERS, TODAY, cfg
from view_rules import COMPANIES, COMPANY_PEOPLE, DOCS, PEOPLE, ROLES, may_view, person, random_roles, random_settings, rule, settings

from rag_api.knowledge_engine import engine as engine_module
from rag_api.knowledge_engine.pg_backend import build_pg_search
from rag_api.knowledge_engine.types import RetrievalQuery
from rag_shared.policy.document_view import not_view_sql, reader, view_sql, viewer
from rag_shared.policy.protection import Gate
from rag_shared.policy_settings import DEFAULTS
from rag_shared.policy_settings.document_view_permissions import DocumentViewPermissions
from rag_shared.policy_settings.roles import DEFAULT_ROLES, RolesPolicy
from rag_shared.sql import Sql, render

DOC_IDS = {f"VR-{n:02d}": doc for n, doc in enumerate(DOCS)}
SPLIT = settings(rule("all", ["ADMIN"], doc_types=["official_policy"]), rule(["ALL_EMP", "own_dept"]), rule(["extra_depts"], doc_types=["official_policy"]))
NARROW = settings(rule("all", ["ADMIN"], doc_types=["ojt_guide"]), rule(["ALL_EMP"], doc_types=["official_policy"]))


def loaded(raw) -> DocumentViewPermissions:
    return DocumentViewPermissions.model_validate_json(json.dumps(raw))


async def _picked(conn, where: Sql) -> set[str]:
    sql, args = render("SELECT d.doc_id FROM document d WHERE d.doc_id LIKE 'VR-%' AND {where}", where=where)
    return {row["doc_id"] for row in await conn.fetch(sql, *args)}


def test_the_sql_picks_what_the_sentences_say():
    """무작위 규칙과 역할 60벌, 회사 예를 전사 관리자와 회사가 만든 역할까지 사람마다. 반대 조건은 그 나머지."""
    async def run():
        async with isolated_db() as db:
            for doc_id, doc in DOC_IDS.items():
                await _insert_doc(db.owner, doc_id, doc_id, doc_type=doc["doc_type"], dept="HR", level=doc["security_level"], allowed=doc["allowed_depts"])
            rnd = [(random_settings(random.Random(seed)), random_roles(random.Random(seed))) for seed in range(60)]
            for raw, roles in (*((raw, ROLES) for raw in COMPANIES.values()), *rnd):
                policy, role_policy = loaded(raw), RolesPolicy.model_validate(roles)
                for ctx in (*PEOPLE, *COMPANY_PEOPLE):
                    v = viewer(ctx, policy, role_policy)
                    want = {doc_id for doc_id, doc in DOC_IDS.items() if may_view(raw, ctx, doc, roles)}
                    assert await _picked(db.owner, view_sql(v)) == want, (raw, roles, ctx)
                    assert await _picked(db.owner, not_view_sql(v)) == DOC_IDS.keys() - want, (raw, roles, ctx)
    asyncio.run(run())


@pytest.mark.parametrize("strategy", ["hybrid", "graph_hybrid"])
@pytest.mark.parametrize("raw", [json.loads(DEFAULTS["document_view_permissions"].model_dump_json()), SPLIT, NARROW], ids=["default", "split", "narrow"])
def test_searching_by_number_gives_the_same_answer(with_pool, monkeypatch, raw, strategy):
    async def go(pool):
        engine = build_pg_search(pool, FakeEmbedder(), cfg(), waits=False).engine
        out = {}
        for few in (engine_module.FEW_VERSIONS, -1):  # -1 이면 늘 처음 조건으로
            monkeypatch.setattr(engine_module, "FEW_VERSIONS", few)
            for name in ("hr", "fin_hr", "admin"):
                for text in ("출장비 정산", "급여 지급", "계약 검토", "휴가"):
                    # 가짜 임베딩은 거리가 같은 조각이 많아, 상위 몇 개의 경계에 걸린 동점이 갈리지 않게
                    q = RetrievalQuery(text, strategy=strategy, include_benchmark=True, gate=Gate.READ, tuning=tuned(candidates__vector=100))
                    res = await engine.retrieve(q, reader(REQUESTERS[name], loaded(raw), DEFAULT_ROLES), today=TODAY)
                    out[few, name, text] = [(c.chunk_id, c.doc.doc_id, round(c.rrf, 12)) for c in res.chunks]
        return out
    out = with_pool(go)
    numbered = {key[1:]: hits for key, hits in out.items() if key[0] != -1}
    assert any(numbered.values()) and numbered == {key[1:]: hits for key, hits in out.items() if key[0] == -1}


@pytest.mark.parametrize("change, back", [
    ("UPDATE document SET security_level = 'A', allowed_depts = ARRAY['LGL'] WHERE doc_id = 'T-ALL'",
     "UPDATE document SET security_level = 'C', allowed_depts = ARRAY['ALL_EMP'] WHERE doc_id = 'T-ALL'"),
    ("UPDATE document_version SET effective_to = DATE '2020-01-01' WHERE version_id = (SELECT current_version_id FROM document WHERE doc_id = 'T-ALL')",
     "UPDATE document_version SET effective_to = NULL WHERE version_id = (SELECT current_version_id FROM document WHERE doc_id = 'T-ALL')")], ids=["closed", "ended"])
def test_a_document_closed_after_the_numbers_were_read_does_not_come_out(with_pool, change, back):
    """번호를 읽은 뒤 닫히거나 효력이 끝난 문서: 본문을 채울 때 처음 조건을 다시 걸어 빠짐. 다시 읽으면 번호에도 없음(남의 문서가 후보 자리를 차지하지 않음)."""
    async def go(pool):
        version = await pool.fetchval("SELECT current_version_id FROM document WHERE doc_id = 'T-ALL'")
        read_twice = []
        engine = build_pg_search(pool, FakeEmbedder(), cfg(), waits=False).engine
        read = engine.store.visible_versions
        who, q = reader(REQUESTERS["fin_hr"], loaded(SPLIT), DEFAULT_ROLES), RetrievalQuery("출장비 정산 절차 계약 휴가 급여", gate=Gate.READ, tuning=TUNING)

        async def closing(flt, limit):
            ids = await read(flt, limit)
            await pool.execute(change)
            read_twice.extend(version in found for found in (ids, await read(flt, limit)))
            return ids
        before = await engine.retrieve(q, who, today=TODAY)
        engine.store.visible_versions = closing
        try:
            after = await engine.retrieve(q, who, today=TODAY)
        finally:
            await pool.execute(back)
        return *({c.doc.doc_id for c in res.chunks} for res in (before, after)), read_twice
    before, after, read_twice = with_pool(go)
    assert read_twice == [True, False]
    assert "T-ALL" in before and "T-ALL" not in after and after


def test_the_default_people_see_what_they_saw():
    """기본값의 사람마다 SQL 이 한 묶음(앞 판과 같은 글)."""
    assert not any("CASE" in view_sql(default_reader(ctx).view).text for ctx in (*PEOPLE, person("ADMIN", None)))
