"""회사마다 다른 근거 판정과 문구(`answer_evidence` · `answer_texts`)를 정책 API 로 저장하면 떠 있는 앱의 다음 요청부터 듣는지(규칙 조립 계획 1절의 회사 나 · 다).

실제 PostgreSQL + `rag_app` · `rag_pipeline`. 앱은 한 번만 띄우고 설정은 `PUT` 으로만 바꾼다. 임베딩 서버가 없어 낱말로만 찾는다.
"""
import asyncio
import json
from types import SimpleNamespace

import pytest
from eval_retrieval import measured_settings
from fakes import FakeLLM
from integration_common import keep_process_dictionary  # noqa: F401 (저절로 도는 fixture)
from test_api_policy_settings import POLICIES_URL, _policy_audits
from test_api_rate_limits import isolated_db
from test_api_request_limits import ADMIN, QA, SEARCH, Setting, running
from test_pipe_startup_accepted_scope import PIPE_UPDATE, Stop, _env, _serve

from rag_api.audit.later import drain
from rag_api.knowledge_engine import term_stats
from rag_pipeline import main as pipeline_main, worker
from rag_pipeline.settings_snapshot import load_pipe_snapshot
from rag_shared.policy_settings import DEFAULTS
from rag_shared.tokenize import tokenize_ko, tsv_source

EMPLOYEE = {"x-actor": "employee_fin"}
OFFICIAL, DISTINCT = {"piece": "official_documents", "min": 1}, {"piece": "distinct_documents", "min": 2}
RAW = {key: DEFAULTS[key].model_dump(mode="json") for key in ("answer_evidence", "answer_texts")}
TRAVEL, PARKING = "출장비 정산 기준", "주차 요금 서식"
# 번호 → (소관, 등급, 열람 부서, 종류, 우선순위, 글)
DOCS = {"R-TRAVEL-1": ("FIN", "C", ["ALL_EMP"], "official_policy", 1, TRAVEL), "R-TRAVEL-2": ("FIN", "C", ["ALL_EMP"], "ojt_guide", 1, TRAVEL),
        "R-PARKING": ("FIN", "C", ["ALL_EMP"], "standard_template", 2, PARKING), "R-SECRET": ("HR", "A", ["HR"], "official_policy", 1, PARKING)}


async def put_document(conn, doc: str) -> None:
    dept, level, depts, kind, tier, text = DOCS[doc]
    await conn.execute("INSERT INTO document (doc_id, title, doc_type, source_tier, knowledge_pack, dept_owner, allowed_depts, security_level)"
                       " VALUES ($1, $2, $3, $4, 'base', $5, $6, $7)", doc, f"{doc} 제목", kind, tier, dept, depts, level)
    vid = await conn.fetchval("INSERT INTO document_version (doc_id, doc_version, raw_markdown, content_hash, version_status, effective_from)"
                              " VALUES ($1, 'v1.0', '-', repeat('0', 64), 'active', '2026-01-01') RETURNING version_id", doc)
    await conn.execute("INSERT INTO chunk (chunk_id, doc_id, version_id, chunk_index, section_path, content, tsv, embedding)"
                       " VALUES ($1 || '::v1.0::c001', $1, $2, 1, '제1조', $3, to_tsvector('simple', $4), $5::halfvec)",
                       doc, vid, text, tsv_source(f"{doc} 제목", "제1조", text), str([1.0] + [0.0] * 1023))
    await conn.execute("UPDATE document SET current_version_id = $1 WHERE doc_id = $2", vid, doc)


class Company:
    def __init__(self, app, client):
        self.app, self.client = app, client
        self.saved = {key: Setting(client, key) for key in RAW}

    async def save(self, key, status=200, **changes):
        return await self.saved[key].put(status, RAW[key] | changes)

    async def ask(self, question, *cited, who=EMPLOYEE, **body):
        """`cited` 는 넘긴 근거의 몇 번째를 인용할지."""
        self.app.state.llm = FakeLLM(lambda ids: {"status": "answered", "answer": [{"text": "답.", "citations": [ids[i]]} for i in cited]}, cfg=self.app.state.cfg)
        r = await self.client.post(QA, headers=who, json={"question": question, **body})
        assert r.status_code == 200, r.text
        return r.json(), len(self.app.state.llm.calls)


def test_each_company_changes_only_its_settings_on_the_running_apps(monkeypatch):
    async def run():
        async with running(monkeypatch) as (owner, app, client, _):
            for doc in ("R-TRAVEL-1", "R-TRAVEL-2", "R-PARKING"):
                await put_document(owner, doc)
            await term_stats.refresh(app.state.engine.keyword)
            company, engine = Company(app, client), app.state.engine

            async def results() -> dict[str, tuple[str, int]]:
                asked = {"양식만": (PARKING, 0), "하나만 인용": (TRAVEL, 0), "둘을 인용": (TRAVEL, 0, 1)}
                return {name: (r["result"], calls) for name, args in asked.items() for r, calls in [await company.ask(*args)]}

            # 회사 가: 저장한 것이 없음
            assert await results() == {"양식만": ("answered", 1), "하나만 인용": ("answered", 1), "둘을 인용": ("answered", 1)}

            # 회사 나: 공식 사규 근거가 없으면 답하지 않음. 면책은 재무 문서에
            saved = await company.save("answer_evidence", checks=[OFFICIAL])
            assert saved["sync_details"] == {"app": "synced", "pipe": None}
            assert await results() == {"양식만": ("insufficient_evidence", 0), "하나만 인용": ("answered", 1), "둘을 인용": ("answered", 1)}
            assert (await company.ask(TRAVEL, 0))[0]["notices"] == []
            await company.save("answer_texts", legal_disclaimer={"text": "재무팀에 확인", "depts": ["FIN"]})
            assert [n["text"] for n in (await company.ask(TRAVEL, 0))[0]["notices"]] == ["재무팀에 확인"]

            # 회사 다: 서로 다른 문서 두 건, 기준 0.55, 자기 문구
            await company.save("answer_evidence", checks=[DISTINCT])
            await company.save("answer_texts", insufficient="두 문서에서 찾지 못했습니다.")
            assert await results() == {"양식만": ("insufficient_evidence", 0), "하나만 인용": ("insufficient_evidence", 1), "둘을 인용": ("answered", 1)}
            assert (await company.ask(TRAVEL, 0))[0]["message"] == "두 문서에서 찾지 못했습니다."
            assert (await company.ask(TRAVEL, 0, doc_ids=["R-TRAVEL-1"]))[0]["result"] == "answered"  # 고른 문서가 하나면 하나로 충분
            half = "출장비 예외"  # 질문 낱말의 절반쯤만 있는 질문
            chunk = SimpleNamespace(lexemes=tokenize_ko(TRAVEL))
            covered = term_stats.top_coverage_chunks([chunk], tokenize_ko(half), term_stats.current())
            assert 0.1 < covered < 0.9
            for least, result in ((round(covered - 0.05, 3), "answered"), (round(covered + 0.05, 3), "insufficient_evidence")):
                await company.save("answer_evidence", coverage={"chunks": 10, "min": least})
                assert (await company.ask(half, 0))[0]["result"] == result
            assert app.state.engine is engine  # 앱도 엔진도 그대로

            # 저장마다 이벤트 로그 한 줄, 다른 종류는 답변과 저장뿐
            await drain()
            audits = await _policy_audits(owner)
            assert [a["key"] for a in audits] == ["answer_evidence", "answer_texts", "answer_evidence", "answer_texts", "answer_evidence", "answer_evidence"]
            assert audits[0]["before"] == RAW["answer_evidence"] and audits[0]["after"]["checks"] == [OFFICIAL]
            kinds = {r["action"] for r in await owner.fetch("SELECT DISTINCT action FROM auth_audit_log")}
            assert kinds == {"policy_update", "qa_answer"}
            versions = json.loads(await owner.fetchval("SELECT run::text FROM answer_run ORDER BY answered_at DESC LIMIT 1"))["versions"]["policy"]
            assert (versions["answer_evidence"], versions["answer_texts"]) == (company.saved["answer_evidence"].version, company.saved["answer_texts"].version)
            assert (await load_pipe_snapshot(owner)).policy_versions  # 두 설정이 저장된 DB 에서 접수 앱 · 워커의 설정 읽기
    asyncio.run(run())


def test_a_hidden_document_does_not_change_the_refusal(monkeypatch):
    """질문의 낱말을 담은 다른 부서 A급이 들어와도, 더한 조건에 막힌 응답은 글자까지 같음."""
    async def run():
        async with running(monkeypatch) as (owner, app, client, _):
            await put_document(owner, "R-PARKING")
            company = Company(app, client)

            async def refusals() -> list[str]:
                await term_stats.refresh(app.state.engine.keyword)
                texts = []
                for checks in ([OFFICIAL], [DISTINCT]):
                    await company.save("answer_evidence", checks=checks)
                    r, calls = await company.ask(PARKING, 0)
                    assert r.pop("trace_id") and (r["result"], calls) == ("insufficient_evidence", 0)
                    texts.append(json.dumps(r, ensure_ascii=False))
                return texts
            before = await refusals()
            await put_document(owner, "R-SECRET")
            assert await refusals() == before
            await drain()
            seen = [json.loads(r["d"])["docs"] for r in await owner.fetch("SELECT detail_json::text AS d FROM auth_audit_log WHERE action = 'qa_answer'")]
            assert seen == [[]] * 4  # 넘기지 않은 문서는 감사에 남지 않음
    asyncio.run(run())


def test_wrong_rules_and_texts_are_refused_with_the_place(monkeypatch):
    async def run():
        async with running(monkeypatch) as (owner, _, client, _):
            company = Company(None, client)
            for key, change, field in (
                    ("answer_evidence", {"similarity_min": 0}, "value.similarity_min"), ("answer_evidence", {"checks": [DISTINCT | {"min": 1}]}, "value.checks.0.min"),
                    ("answer_evidence", {"checks": [DISTINCT | {"min": 3}], "evidence_chunks": 2}, "value"), ("answer_texts", {"insufficient": "두\n줄"}, "value.insufficient"),
                    ("answer_texts", {"standard_template_header": "{title:>9999999}"}, "value.standard_template_header"),
                    ("answer_texts", {"legal_disclaimer": {"depts": ["FIN", "NOPE"]}}, "value.legal_disclaimer.depts")):
                assert (await company.save(key, 422, **change))["error"]["field"] == field
            assert not await owner.fetchval("SELECT count(*) FROM system_setting WHERE setting_key = ANY($1::text[])", list(RAW))
            listed = {i["key"]: i for i in (await client.get(POLICIES_URL, headers=ADMIN)).json()["items"]}
            assert all(listed[key]["value"] == RAW[key] and listed[key]["is_default"] for key in RAW)
            for key in RAW:  # 조회한 값을 그대로 다시 저장할 수 있음
                await company.saved[key].put(value=listed[key]["value"])
    asyncio.run(run())


def test_the_cooperation_text_is_the_same_in_the_three_places(monkeypatch):
    """검색 안내 · 답변 안내 · 원문 `403`."""
    async def run():
        async with running(monkeypatch) as (owner, app, client, _):
            await owner.execute("INSERT INTO document (doc_id, title, doc_type, source_tier, knowledge_pack, dept_owner, allowed_depts, security_level, is_discoverable)"
                                " VALUES ('R-HR', '복리후생 규정', 'official_policy', 1, 'base', 'HR', ARRAY['HR'], 'B', TRUE)")
            vid = await owner.fetchval("INSERT INTO document_version (doc_id, doc_version, raw_markdown, content_hash, version_status, effective_from)"
                                       " VALUES ('R-HR', 'v1.0', '-', repeat('0', 64), 'active', '2026-01-01') RETURNING version_id")
            await owner.execute("UPDATE document SET current_version_id = $1 WHERE doc_id = 'R-HR'", vid)
            company = Company(app, client)
            await company.save("answer_texts", cooperation_request="{dept_name}({dept_owner}) 포털에서 신청")
            name = app.state.settings_snapshot.departments["HR"]
            searched = await client.post(SEARCH, headers=EMPLOYEE, json={"query": "복리후생"})
            answered, _ = await company.ask("복리후생", 0)
            opened = await client.get("/api/v1/documents/R-HR", headers=EMPLOYEE)
            assert opened.status_code == 403
            texts = [searched.json()["notices"][0]["text"], answered["notices"][0]["text"], opened.json()["error"]["text"]]
            assert texts == [f"{name}(HR) 포털에서 신청"] * 3
    asyncio.run(run())


def test_the_intake_app_the_worker_and_the_evaluation_meet_the_saved_settings(monkeypatch, tmp_path):
    """접수 앱과 워커는 이 설정을 읽지 않음: 저장된 줄이 있어도 시작 확인을 지나 다음 단계로 감. 평가는 읽음."""
    async def stop(*args, **kwargs):
        raise Stop

    def stop_sync(*args, **kwargs):
        raise Stop

    async def run():
        async with isolated_db() as db:
            await db.owner.execute("REVOKE UPDATE ON pipeline_job FROM rag_pipeline")  # 팀 DB 의 권한(열 단위)으로: 시작 확인이 봄
            await db.owner.execute(f"GRANT UPDATE ({', '.join(PIPE_UPDATE)}) ON pipeline_job TO rag_pipeline")
            for key, change in (("answer_evidence", {"checks": [DISTINCT]}), ("answer_texts", {"insufficient": "회사 문구"})):
                await db.owner.execute("INSERT INTO system_setting (setting_key, setting_value) VALUES ($1, $2::jsonb)", key, json.dumps(RAW[key] | change))
            _env(monkeypatch, db)
            monkeypatch.setattr(pipeline_main, "create_limiter", stop)
            monkeypatch.setattr(worker, "build_original_store", stop_sync)
            for start in (_serve, worker.main):
                with pytest.raises(Stop):
                    await start()
            assert await load_pipe_snapshot(db.owner)
            # 평가도 파일을 주지 않으면 앱과 같은 값으로 잼
            saved = await measured_settings(None, db.dsn("rag_app"))
            assert (saved.source, saved.texts.insufficient, [c.piece for c in saved.evidence.checks]) == ("database", "회사 문구", ["distinct_documents"])
            (tmp_path / "settings.json").write_text("{}")
            given = await measured_settings(tmp_path / "settings.json", db.dsn("rag_app"))
            assert given == (DEFAULTS["answer_evidence"], DEFAULTS["answer_texts"], DEFAULTS["search_tuning"], "file")
    asyncio.run(run())
