"""사전 화면을 관리 목록을 지나가지 않는 사람에게 열었을 때: 볼 수 없는 문서와 용어가 번호 · 글 · 수 어디에도 나오지 않는지(서비스 기획서 v2.0 47줄). 실제 `rag_app`."""
import asyncio
import json
import random
from contextlib import asynccontextmanager
from dataclasses import replace
from uuid import UUID

import pytest
from integration_common import apply_increment
from readers import default_reader
from test_api_documents_admin import _ctx
from test_api_rate_limits import isolated_db, role_pool
from test_feature_rules_before import CANDIDATE_IDS, CANDIDATES, CONCEPTS, seed_features
from test_view_rules_db import loaded
from view_rules import COMPANIES, COMPANY_PEOPLE, MINE, PEOPLE, random_roles, random_settings, rule, settings

from rag_api.contracts.ontology import ConceptListQuery, ConceptUpdateRequest
from rag_api.contracts.ontology_candidates import CandidateApproveRequest, CandidateListQuery, CandidateRejectRequest
from rag_api.settings import ontology_admin, ontology_candidates
from rag_shared.concept_access import concept_in_view, concept_view_sql
from rag_shared.concept_input import ConceptCreateRequest
from rag_shared.errors import ApiError
from rag_shared.policy.document_view import reader, viewer
from rag_shared.policy_settings import DEFAULTS
from rag_shared.policy_settings.roles import RolesPolicy
from rag_shared.sql import Sql, render

FIN, HR_EMP, ADMIN = _ctx(UUID(int=2097), "EMPLOYEE", "FIN"), _ctx(UUID(int=2097), "EMPLOYEE", "HR"), _ctx(UUID(int=2097), "ADMIN", "COMMON")
HR_ADMIN, CHIEF = _ctx(UUID(int=2097), "ADMIN", "HR"), _ctx(UUID(int=2097), "COMPANY_ADMIN", "COMMON")
SECRET = ["인사말", "인사문서말", "올라간말", "R-A-IN", "R-A-OUT", "F-UPGRADED", "새말둘", "새말넷", "고친 뜻"]  # 재무 사원이 못 보는 용어 · 문서 · 후보의 글


def edit(pool, ctx) -> ontology_admin.Edit:
    return ontology_admin.Edit(pool, default_reader(ctx), "t", None, DEFAULTS["ontology_policy"], DEFAULTS["input_pii_policy"].block_types, DEFAULTS["request_limits"], DEFAULTS["document_view_permissions"])


@asynccontextmanager
async def dictionary():
    async with isolated_db() as db:
        for name in ("20261209_01_review_task_update_grant", "20261221_01_rag_app_feedback_ontology_update"):
            await apply_increment(db.owner, name)
        await seed_features(db.owner)
        # 재무팀에만 열린 문서와 용어. 인사 문서(R-B)는 인사팀에만
        await db.owner.execute("UPDATE document SET allowed_depts = ARRAY['HR'] WHERE doc_id = 'R-B'")
        await db.owner.execute("INSERT INTO ontology_concept (concept_id, canonical_term, synonyms, description, knowledge_pack, dept_owner, security_level, allowed_depts) VALUES ('F-FIN', '재무말', '{}', '재무말 뜻', 'base', 'FIN', 'B', ARRAY['FIN'])")
        async with role_pool(db, "rag_app") as pool:
            yield db.owner, pool


async def refused(coro) -> tuple:
    with pytest.raises(ApiError) as raised:
        await coro
    return raised.value.http_status, raised.value.extra.get("field")


def test_the_sql_of_a_term_says_what_the_function_says():
    """회사 예와 무작위 규칙 · 역할 40벌, 사람마다. 출처 문서의 종류를 모르는 용어도."""
    terms = [(level, depts, kind) for level, depts in (("B", ["HR"]), ("B", ["FIN", "LGL"]), ("C", ["ALL_EMP"]), ("D", ["PUBLIC"]), ("A", ["HR"])) for kind in (None, "official_policy", "ojt_guide")]

    async def run():
        async with isolated_db() as db:
            rnd = [(random_settings(random.Random(seed)), random_roles(random.Random(seed))) for seed in range(40)]
            for raw, roles in (*((raw, DEFAULTS["roles"].model_dump(mode="json", exclude_defaults=True)) for raw in COMPANIES.values()), *rnd):
                for ctx in (*PEOPLE, *COMPANY_PEOPLE):
                    v = viewer(ctx, loaded(raw), RolesPolicy.model_validate(roles))
                    sql, args = render("SELECT {seen} FROM unnest({levels}::text[], {depts}::text[], {kinds}::text[]) WITH ORDINALITY AS t(level, depts, kind, n) ORDER BY n",
                                       seen=concept_view_sql(v, Sql("t.level"), Sql("string_to_array(t.depts, ',')"), Sql("t.kind")),
                                       levels=[t[0] for t in terms], depts=[",".join(t[1]) for t in terms], kinds=[t[2] for t in terms])
                    assert [r[0] for r in await db.owner.fetch(sql, *args)] == [concept_in_view(v, *t) for t in terms], (raw, roles, ctx)
    asyncio.run(run())


def test_a_finance_employee_sees_and_changes_only_the_terms_open_to_them():
    async def run():
        async with dictionary() as (owner, pool):
            who = edit(pool, FIN)
            listed = await ontology_admin.list_concepts(pool, ConceptListQuery(), who.who, "t")
            assert {c.concept_id for c in listed.concepts if c.concept_id.startswith("F-")} == {"F-PLAIN", "F-OLD", "F-FIN"}
            assert not [word for word in (*SECRET, "R-B") if word in listed.model_dump_json()]
            assert next(c.related_doc_ids for c in listed.concepts if c.concept_id == "F-PLAIN") == ["R-C", "R-GONE"]
            for concept in ("F-HR", "F-HR-DOC", "F-UP", "F-NONE"):  # 못 보는 것은 없는 것과 같음
                assert await refused(ontology_admin.update_concept(who, concept, ConceptUpdateRequest(description="고침"))) == (404, None)
                assert await refused(ontology_admin.revoke_concept(who, concept, ontology_admin.ConceptRevokeRequest())) == (404, None)
            before = await owner.fetch("SELECT * FROM ontology_concept ORDER BY concept_id")

            async def create(**fields):
                return await ontology_admin.create_concept(who, ConceptCreateRequest(concept_id="F-MADE", canonical_term="만든말", description="뜻", **fields))
            assert await refused(create(security_level="B", allowed_depts=["HR"])) == (422, "allowed_depts")
            assert await refused(create(related_doc_ids=["R-B"])) == await refused(create(related_doc_ids=["R-NONE"])) == (422, "related_doc_ids")
            assert await refused(ontology_admin.update_concept(who, "F-FIN", ConceptUpdateRequest(allowed_depts=["HR"]))) == (422, "allowed_depts")
            assert await owner.fetch("SELECT * FROM ontology_concept ORDER BY concept_id") == before
            made = await create(security_level="B", allowed_depts=["FIN", "HR"])
            assert made.allowed_depts == ["FIN", "HR"]
            changed = await ontology_admin.update_concept(who, "F-PLAIN", ConceptUpdateRequest(related_doc_ids=["R-C"]))
            assert changed.related_doc_ids == ["R-C"]  # 못 보는 번호는 응답에 없고 저장값에는 남음
            assert await owner.fetchval("SELECT related_doc_ids FROM ontology_concept WHERE concept_id = 'F-PLAIN'") == ["R-B", "R-A-IN", "R-A-OUT", "R-C"]
    asyncio.run(run())


def test_a_term_the_editor_may_not_see_is_not_named_when_the_words_collide():
    """열람 값은 같지만 출처 문서의 종류가 닫힌 용어와 표기가 겹침: 겹친 말만 알려 주고 그 용어의 번호는 없음."""
    policies_only = settings(rule(MINE, doc_types=["official_policy"]))

    async def run():
        async with dictionary() as (owner, pool):
            await owner.execute("UPDATE document SET allowed_depts = ARRAY['HR'] WHERE doc_id = 'R-B'")
            body = ConceptCreateRequest(concept_id="F-MADE", canonical_term="인사문서말", description="뜻", security_level="B", allowed_depts=["HR"])
            assert await refused(ontology_admin.create_concept(replace(edit(pool, HR_EMP), who=default_reader(ADMIN)), body)) == (422, "allowed_depts")
            for who, named in ((reader(HR_EMP, loaded(policies_only), DEFAULTS["roles"]), False), (default_reader(HR_EMP), True),
                               (default_reader(HR_ADMIN), True), (default_reader(CHIEF), True)):
                with pytest.raises(ApiError) as raised:
                    await ontology_admin.create_concept(replace(edit(pool, HR_EMP), who=who), body)
                assert raised.value.extra["detail"] == {"reason": "TERM_CONFLICT", "term": "인사문서말"} | ({"concept_id": "F-HR-DOC"} if named else {})
    asyncio.run(run())


def test_candidates_the_editor_may_not_see_are_absent_from_the_page_and_the_count():
    async def run():
        async with dictionary() as (owner, pool):
            async def pages(ctx, limit):
                found, cursor = [], None
                while True:
                    page = await ontology_candidates.list_candidates(pool, CandidateListQuery(limit=limit, cursor=cursor), default_reader(ctx), "t")
                    assert len(page.candidates) == limit or page.next_cursor is None  # 걸러 낸 자리가 비지 않음
                    found, cursor = found + page.candidates, page.next_cursor
                    if cursor is None:
                        return found
            names = {task: name for name, task in CANDIDATE_IDS.items()}
            want = {"FIN": ["출처 없음"], "ADMIN": ["출처 없음"],
                    "HR": ["출처 없음", "인사 문서만", "인사 B 값", "인사 문서", "인사말 고침"],
                    "HR_ADMIN": ["출처 없음", "인사 문서만", "인사 B 값", "인사 문서", "인사말 고침"]}
            for key, ctx in (("FIN", FIN), ("ADMIN", ADMIN), ("HR", HR_EMP), ("HR_ADMIN", HR_ADMIN)):
                for limit in (1, 2, 50):
                    assert [names[c.task_id] for c in await pages(ctx, limit)] == want[key], (key, limit)
            assert (await pages(FIN, 50))[0].payload.get("values", {}).get("related_doc_ids") == []  # R-B 는 인사팀 문서
            for name in CANDIDATES.keys() - set(want["FIN"]):
                task = CANDIDATE_IDS[name]
                assert await refused(ontology_candidates.get_candidate(pool, task, default_reader(FIN), "t")) == (404, None)
                assert await refused(ontology_candidates.approve_candidate(edit(pool, FIN), task, CandidateApproveRequest())) == (404, None)
                assert await refused(ontology_candidates.reject_candidate(edit(pool, FIN), task, CandidateRejectRequest(reason="아님"))) == (404, None)
            assert await owner.fetchval("SELECT count(*) FROM review_task WHERE decided_by IS NOT NULL") == 0
    asyncio.run(run())


BY_HAND = {"origin": "dept_manager", "scope": None}  # 사람의 새 용어는 적어 낸 값이 그때 값
UNKNOWN = {"요청 때 범위 없음": {"scope": None}, "빈 범위": {"scope": {}}, "등급만": {"scope": {"security_level": "B"}}, "부서만": {"scope": {"allowed_depts": ["ALL_EMP"]}}, "없어진 출처": {"source_doc_id": "R-GONE"},
           "사람 · 부서 없음": BY_HAND | {"values": {"security_level": "B"}}, "사람 · 등급 없음": BY_HAND | {"values": {}}, "사람 · 값 없음": BY_HAND | {"values": None}}


@pytest.mark.parametrize("change", UNKNOWN.values(), ids=UNKNOWN)
def test_a_candidate_whose_range_is_unknown_is_closed_to_the_editor_only(change):
    async def run():
        async with dictionary() as (owner, pool):
            task = CANDIDATE_IDS["출처 없음"]
            await owner.execute("UPDATE review_task SET payload_json = payload_json || $2::jsonb WHERE task_id = $1", task, json.dumps(change))
            assert await refused(ontology_candidates.get_candidate(pool, task, default_reader(FIN), "t")) == (404, None)
            assert (await ontology_candidates.get_candidate(pool, task, default_reader(ADMIN), "t")).task_id == task
    asyncio.run(run())


def test_every_seeded_term_is_judged():
    assert set(CONCEPTS) == {"F-PLAIN", "F-HR", "F-HR-DOC", "F-UP", "F-OLD"}  # 자료가 늘면 위의 기대값도 봄


SAVED = "SELECT (SELECT count(*) FROM ontology_concept) || '/' || (SELECT count(*) FROM auth_audit_log)"


def test_a_wrong_value_never_tells_whether_a_number_is_taken():
    """번호 겹침은 권한과 값을 본 뒤에: 틀린 값이면 못 보는 용어의 번호든 없는 번호든 같은 답이고, 아무것도 남지 않음(시나리오 05 112줄, 22차 81줄)."""
    wrong = {"등급 짝": {"security_level": "B", "allowed_depts": ["ALL_EMP"]}, "못 보는 부서": {"security_level": "B", "allowed_depts": ["HR"]}, "없는 부서": {"dept_owner": "NOPE"}, "못 보는 관련 문서": {"related_doc_ids": ["R-A-OUT"]}}

    async def run():
        async with dictionary() as (owner, pool):
            async def add(number, more):
                body = ConceptCreateRequest(**{"concept_id": number, "canonical_term": "물어본말", "description": "뜻"} | more)
                with pytest.raises(ApiError) as raised:
                    await ontology_admin.create_concept(edit(pool, FIN), body)
                return raised.value.http_status, raised.value.code, raised.value.message, raised.value.extra
            before = await owner.fetchval(SAVED)
            for name, more in wrong.items():
                answers = [await add(number, more) for number in ("F-HR", "F-HR-DOC", "F-UP", "F-NOWHERE")]
                assert answers[0][0] == 422 and all(answer == answers[0] for answer in answers), (name, answers)
            assert (await add("F-HR", {}))[0] == 409  # 맞는 값이면 겹침을 알려 줌. 없는 번호면 용어와 감사가 남음
            assert await owner.fetchval(SAVED) == before
    asyncio.run(run())
