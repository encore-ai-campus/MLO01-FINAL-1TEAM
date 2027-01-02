"""회사마다 다른 검색 조정(`search_tuning`)을 정책 API 로 저장하면 떠 있는 앱의 다음 요청부터 듣는지. 찾기뿐 아니라 이전 자료와 원문 보기의 흐름도까지.

실제 PostgreSQL + `rag_app`. 앱은 한 번만 띄우고 설정은 `PUT` 으로만 바꾼다. 임베딩 서버가 없어 낱말로만 찾는다.
"""
import asyncio

from integration_common import keep_process_dictionary  # noqa: F401 (저절로 도는 fixture)
from test_api_archive_search import add_document, front
from test_api_policy_settings import _policy_audits
from test_api_request_limits import SEARCH, Setting, running

from rag_api.settings import ontology
from rag_shared.policy_settings import DEFAULTS

EMPLOYEE = {"x-actor": "employee_fin"}
LONG = "출장비 정산 기준을 적은 문장입니다. " * 60


def changed(**parts) -> dict:
    raw = DEFAULTS["search_tuning"].model_dump(mode="json")
    return raw | {part: raw[part] | value for part, value in parts.items()}


def test_the_running_app_follows_the_saved_numbers(monkeypatch):
    async def run():
        async with running(monkeypatch) as (owner, app, client, _):
            await add_document(owner, "T-1", published=front(LONG), archived=front("옛 " + LONG), archived_chunks=True, chunks=[("제1조", LONG)])
            await add_document(owner, "T-2", published=front("여비를 받는 절차"), chunks=[("제1조", "여비를 받는 절차")])
            await add_document(owner, "T-3", published=front("다음 단계"), chunks=[("제1조", "다음 단계")])
            for before, after in (("T-1", "T-2"), ("T-2", "T-3")):
                await owner.execute("INSERT INTO knowledge_assertion (relation_type, subject_key, subject_name, object_key, object_name, condition_json, source_doc_id, evidence_version_id, security_level,"
                                    " allowed_depts, status) SELECT 'precedes', $1::varchar, $1::varchar, $2::varchar, $2::varchar, '{}', doc_id, current_version_id, 'C', ARRAY['ALL_EMP'], 'approved'"
                                    " FROM document WHERE doc_id = $1::varchar", before, after)
            await owner.execute("INSERT INTO ontology_concept (concept_id, canonical_term, synonyms, description, knowledge_pack, dept_owner, allowed_depts, security_level, status)"
                                " VALUES ('CON-T-1', '출장비', ARRAY['여비'], '설명', 'base', 'FIN', ARRAY['ALL_EMP'], 'C', 'approved')")
            await ontology.reload_if_changed(owner)
            rule, engine = Setting(client, "search_tuning"), app.state.engine

            async def look() -> tuple[list[str], int, int, int]:
                """(찾은 문서, 발췌 길이, 이전 자료 발췌 길이, 흐름도의 다음 단계 수)."""
                found = (await client.post(SEARCH, headers=EMPLOYEE, json={"query": "출장비"})).json()["documents"]
                old = (await client.post("/api/v1/search/archive", headers=EMPLOYEE, json={"query": "출장비"})).json()["results"]
                seen = (await client.get("/api/v1/documents/T-1", headers=EMPLOYEE)).json()
                return [d["doc_id"] for d in found], len(found[0]["snippets"][0]["text"]), len(old[0]["snippet"]), len(seen["workflow"]["next_steps"])

            docs, snippet, old_snippet, steps = await look()
            assert (sorted(docs), snippet, steps) == (["T-1", "T-2"], 200, 2)  # 저장한 것이 없음: 동의어로 넓힘

            assert (await rule.put(200, changed(expansion={"mode": "off"})))["sync_details"] == {"app": "synced", "pipe": None}
            assert (await look())[0] == ["T-1"]
            await rule.put(200, changed(expansion={"mode": "hierarchical"}))
            assert (await look())[0] == ["T-1", "T-2"]
            await rule.put(200, changed(expansion={"mode": "hierarchical"}, fusion={"expansion": 0}))
            assert (await look())[0] == ["T-1"]
            await rule.put(200, changed(expansion={"mode": "off"}, display={"snippet_chars": 50}, graph={"hops": 1}))
            docs, short, old_short, steps = await look()
            assert (docs, short, steps) == (["T-1"], 50, 1) and old_short <= 65 < old_snippet  # 이전 자료는 <mark> 만큼 더 긺
            await rule.put(422, changed(candidates={"keyword": 101}))
            assert app.state.engine is engine  # 앱도 엔진도 그대로

            audits = await _policy_audits(owner)
            assert [a["key"] for a in audits] == ["search_tuning"] * 4 and audits[-1]["after"]["display"]["snippet_chars"] == 50
    asyncio.run(run())
