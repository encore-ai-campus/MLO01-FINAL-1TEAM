"""회사가 저장한 문서 보기 규칙(`document_view_permissions`)이 두 앱의 모든 길에서 듣는지. 실제 PostgreSQL + `rag_app` · `rag_pipeline`.

회사 예마다 규칙을 정책 API 로 저장하고 다시 시작하지 않은 채 묻는다. 막힌 문서는 번호 · 제목 · 본문 조각이 검색 · 답변 · 원문 · 지난 판 · 흐름도 · 용어 ·
신고 · 관리 · 올리기의 어느 응답에도 없어야 하고, 보이는 문서는 직접 열려야 한다. 기대값은 규칙의 문장(`view_rules.may_view`)이다.
"""
import asyncio
import json
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from unittest.mock import patch
from uuid import UUID, uuid4

import httpx
import pytest
from integration_common import apply_increment, keep_process_dictionary  # noqa: F401 (저절로 도는 fixture)
from storage_fakes import MemoryOriginalStore
from test_api_rate_limits import http, isolated_db
from test_api_settings import SYNC_TOKEN, _base_app_env, _base_pipe_env, _seed_base
from view_rules import COMPANIES, MADE, ONE_PERSON, may_view, person

from rag_api import main as api_main
from rag_api.audit import later
from rag_api.settings import ontology
from rag_api.settings.pipe_sync import PipeSyncClient
from rag_pipeline import main as pipe_main
from rag_shared.current_version import today_kst
from rag_shared.policy_settings import DEFAULTS, PIPE_KEYS
from rag_shared.tokenize import tsv_source

KEY, POLICIES, UPLOAD = "document_view_permissions", "/admin/v1/settings/policies", "/admin/v1/ingestion/uploads"
WORDS = "출장비 정산 기준"
# 번호 → (소관, 등급, 열람 부서, 종류)
DOCS = {
    "V-LGL-B": ("LGL", "B", ["LGL"], "official_policy"), "V-FIN-B": ("FIN", "B", ["FIN"], "official_policy"), "V-FIN-O": ("FIN", "B", ["FIN"], "ojt_guide"),
    "V-HR-B": ("HR", "B", ["HR"], "official_policy"), "V-HR-A": ("HR", "A", ["HR"], "official_policy"), "V-LGL-A": ("LGL", "A", ["LGL"], "official_policy"),
    "V-ALL-C": ("HR", "C", ["ALL_EMP"], "official_policy"), "V-ALL-R": ("FIN", "C", ["ALL_EMP"], "benchmark_reference"), "V-HUB-D": ("HR", "D", ["PUBLIC"], "official_policy"),
}
USERS = {n: UUID(int=5000 + n) for n in range(12)}
PEOPLE = {
    "admin": person("ADMIN", "HR", user=USERS[0]), "mgr_fin": person("DEPT_MANAGER", "FIN", user=USERS[1]), "mgr_hr": person("DEPT_MANAGER", "HR", user=USERS[2]),
    "new_hr": person("NEW_HIRE", "HR", user=USERS[3]), "emp_fin": person("EMPLOYEE", "FIN", user=USERS[4]), "emp_hr_fin": person("EMPLOYEE", "HR", ["FIN"], user=USERS[5]),
    "emp_lgl": person("EMPLOYEE", "LGL", user=USERS[6]), "mgr_lgl": person("DEPT_MANAGER", "LGL", user=USERS[7]), "one": person("EMPLOYEE", "FIN", user=ONE_PERSON),
    "emp_hr": person("EMPLOYEE", "HR", user=USERS[11]),
    "company_admin": person("COMPANY_ADMIN", "EXEC", user=USERS[10]), "head": person("DIVISION_HEAD", "FIN", user=USERS[8]), "chief": person("C_LEVEL", "EXEC", user=USERS[9]),  # 회사가 역할을 만들기 전에는 공개 문서만
}
# 회사 예 → 이 규칙으로 달라지는 사람(답이 바뀌는 문서가 있어야 함). 나머지는 그대로여야 함
CHANGED = {"신입은 자기 부서만": {"admin", "new_hr"}, "재무팀은 법무팀 B급도": {"admin", "mgr_fin", "emp_fin", "one"}, "겸직 부서는 사규만": {"admin", "emp_hr_fin"},
           "참고 사례는 인사팀만": {"admin", "mgr_fin", "emp_fin", "emp_lgl", "one"}, "한 사람에게만 법무팀": {"admin", "one"}, "시스템 관리자도 다른 부서 B급을 못 봄": set()}


def mark(doc: str) -> str:
    """그 문서의 글에만 있는 낱말."""
    return "표지" + doc.replace("-", "").lower()


def term(doc: str) -> str:
    return "용어" + doc.replace("-", "").lower()


def file_of(doc: str, *, owner: str | None = None) -> str:
    dept, level, depts, kind = DOCS[doc]
    return (f"---\ndoc_id: {doc}\ntitle: {doc} 규정\ndoc_type: {kind}\nsource_tier: 1\nknowledge_pack: base\ndept_owner: {owner or dept}\nsecurity_level: {level}\n"
            f"allowed_depts: [{', '.join(depts)}]\neffective_from: '2026-01-01'\n---\n# {doc}\n\n### 제1조\n{WORDS} {mark(doc)}\n")


async def seat(conn, name: str) -> None:
    """그 사람의 계정. 회사가 만든 역할의 사람은 그 역할을 저장한 시험이 부름."""
    ctx = PEOPLE[name]
    await conn.execute("INSERT INTO account_role (role_id) VALUES ($1) ON CONFLICT DO NOTHING", ctx.role.lower())
    await conn.execute("INSERT INTO user_account (user_id, login_id, name, requested_dept_code, dept_code, extra_depts, role, status, approved_at)"
                       " VALUES ($1, $2, $2, $3, $3, $4, $5, 'active', NOW())", ctx.user_id, f"view-{name}", ctx.dept_code, list(ctx.extra_depts), ctx.role.lower())


async def seed(conn) -> None:
    await _seed_base(conn)
    await conn.execute("INSERT INTO department (dept_code, default_name, layer_group, ad_group_name) VALUES ('EXEC', '경영진', 'common', 'grp_exec') ON CONFLICT DO NOTHING")
    for name, ctx in PEOPLE.items():
        if ctx.role not in MADE:
            await seat(conn, name)
    for doc, (dept, level, depts, kind) in DOCS.items():
        await conn.execute("INSERT INTO document (doc_id, title, doc_type, source_tier, knowledge_pack, dept_owner, allowed_depts, security_level) VALUES ($1, $2, $3, 1, 'base', $4, $5, $6)",
                           doc, f"{doc} 규정", kind, dept, depts, level)
        if level != "A":
            await conn.execute("INSERT INTO ontology_concept (concept_id, canonical_term, synonyms, related_doc_ids, description, knowledge_pack, dept_owner, security_level, allowed_depts,"
                               " status, is_active, source_doc_id) VALUES ($1, $2, '{}', '{}', $3, 'base', $4, $5, $6, 'approved', TRUE, $7)", f"CON-{doc}", term(doc), f"뜻 {mark(doc)}", dept, level, depts, doc)
    ontology._current = None
    await ontology.reload_if_changed(conn)  # 조각을 자를 사전
    for doc in DOCS:
        for tag, status in (("v1.0", "archived"), ("v2.0", "active")):
            text = f"{WORDS} {mark(doc)}"
            vid = await conn.fetchval("INSERT INTO document_version (doc_id, doc_version, raw_markdown, content_hash, version_status, effective_from, effective_to)"
                                      " VALUES ($1, $2, $3, repeat('0', 64), $4, '2026-01-01', $5) RETURNING version_id", doc, tag, file_of(doc), status,
                                      date(2026, 5, 31) if status == "archived" else None)
            await conn.execute(f"INSERT INTO {'chunk' if status == 'active' else 'chunk_history'} (chunk_id, doc_id, version_id, chunk_index, section_path, content, tsv, embedding)"
                               " VALUES ($1, $2, $3, 1, '제1조', $4, to_tsvector('simple', $5), $6::halfvec)", f"{doc}::{tag}::c001", doc, vid, text,
                               tsv_source(f"{doc} 규정", "제1조", text), str([1.0] + [0.0] * 1023))
            if status == "active":
                await conn.execute("UPDATE document SET current_version_id = $1 WHERE doc_id = $2", vid, doc)
        if doc != "V-HUB-D":
            await conn.execute("INSERT INTO knowledge_assertion (relation_type, subject_key, subject_name, object_key, object_name, condition_json, source_doc_id, evidence_version_id, security_level,"
                               " allowed_depts, status) SELECT 'precedes', doc_id, doc_id, $1::varchar, $1::varchar, '{}', doc_id, current_version_id, 'D', ARRAY['PUBLIC'], 'approved'"
                               " FROM document WHERE doc_id = 'V-HUB-D'", doc)
        # 그 문서 하나를 인용한 신고. 답변에 그 문서의 글이 옮겨져 있음
        await conn.execute("INSERT INTO answer_feedback (user_id, dept_code, feedback_type, query_text, answer_snapshot, cited_chunk_ids, cited_version_ids, created_at)"
                           " SELECT $1, 'HR', 'error_report', $2, $3, ARRAY[$4::varchar || '::v2.0::c001'], ARRAY[current_version_id], NOW() FROM document WHERE doc_id = $4",
                           USERS[2], f"신고 {DOCS[doc][0]}", f"답변 {mark(doc)}", doc)


def _memory_store(cfg):
    return MemoryOriginalStore(cfg.raw_bucket)


async def _sign_in(request):
    name = request.headers.get("x-actor")
    return PEOPLE[name].model_copy(update={"snapshot_at": datetime.now(UTC)})


@asynccontextmanager
async def both_apps(monkeypatch, sign_in=_sign_in):
    """설정을 주기로 다시 읽지 않는(60초) 두 앱: 저장이 곧바로 듣는지."""
    async with isolated_db() as db:
        await seed(db.owner)
        for k, v in _base_app_env(db.dsn("rag_app"), {"SETTINGS_REFRESH_S": "60", "SEARCH_MIN_MS": "0"}).items():
            monkeypatch.setenv(k, v)
        app = api_main.create_app(auth_resolver=sign_in)
        async with app.router.lifespan_context(app), http(app) as client:
            for k, v in _base_pipe_env(db.dsn("rag_pipeline"), {"SETTINGS_REFRESH_S": "60"}).items():
                monkeypatch.setenv(k, v)
            pipe = pipe_main.create_app(auth_resolver=sign_in)
            with patch.object(pipe_main, "build_original_store", side_effect=_memory_store):
                async with pipe.router.lifespan_context(pipe), httpx.AsyncClient(base_url="https://pipe.internal", transport=httpx.ASGITransport(app=pipe)) as intake:
                    app.state.pipe_sync_client = PipeSyncClient(intake, token=SYNC_TOKEN, timeout_s=5.0)
                    yield db.owner, client, intake


class Asker:
    """한 사람이 모든 길로 물은 것. `texts` 는 받은 응답 전부, `opened` 는 직접 열린 문서."""
    def __init__(self, owner, client, intake, name: str, *, manages: bool = False):
        self.manages = manages  # 회사가 만든 역할에 관리와 신고 검수를 열었는지
        self.owner, self.client, self.intake, self.name, self.head = owner, client, intake, name, {"x-actor": name}
        self.texts: dict[str, str] = {}
        self.opened, self.found, self.uploadable = set(), set(), set()

    async def ask(self, path: str, method: str, url: str, *, ok=(200,), app=None, **kw) -> httpx.Response:
        r = await (app or self.client).request(method, url, headers=self.head, **kw)
        assert r.status_code in ok, (self.name, path, r.status_code, r.text[:300])
        self.texts[path] = r.text
        return r

    async def everything(self) -> "Asker":
        ctx = PEOPLE[self.name]
        found = await self.ask("검색", "POST", "/api/v1/search/documents", json={"query": WORDS, "include_benchmark": True, "limit": 20})
        self.found = {hit["doc_id"] for part in ("documents", "reference_cases", "reference_templates") for hit in found.json()[part]}
        await self.ask("답변", "POST", "/api/v1/qa/answers", json={"question": WORDS})
        await self.ask("이전 자료", "POST", "/api/v1/search/archive", json={"query": WORDS, "limit": 20})
        await self.ask("흐름도", "GET", "/api/v1/documents/V-HUB-D")
        for doc in DOCS:
            now = await self.ask(f"원문 {doc}", "GET", f"/api/v1/documents/{doc}", ok=(200, 404))
            old = await self.ask(f"지난 판 {doc}", "GET", f"/api/v1/documents/{doc}", params={"doc_version": "v1.0"}, ok=(200, 404))
            assert now.status_code == old.status_code, (self.name, doc)
            if now.status_code == 200:
                self.opened.add(doc)
            await self.ask(f"용어 {doc}", "POST", "/api/v1/search/documents", json={"query": term(doc)})
            await self.ask(f"고른 문서 {doc}", "POST", "/api/v1/qa/answers", json={"question": WORDS, "doc_ids": [doc]})
            up = await self.ask(f"올리기 {doc}", "POST", UPLOAD, app=self.intake, ok=(403, 404, 422), data={"mode": "new_version", "doc_id": doc},
                                files={"file": ("a.md", file_of(doc, owner="OPS").encode())})  # 소관을 바꾸는 판이라 볼 수 있어도 접수되지는 않음
            if up.status_code != 404:
                self.uploadable.add(doc)
        if ctx.role in ("ADMIN", "DEPT_MANAGER", "COMPANY_ADMIN") or self.manages:
            await self.ask("관리 목록", "GET", "/admin/v1/documents")
            for doc in DOCS:
                await self.ask(f"관리 상세 {doc}", "GET", f"/admin/v1/documents/{doc}", ok=(200, 404))
            reports = await self.ask("신고 목록", "GET", "/admin/v1/feedback", params={"limit": 50})
            for item in reports.json()["feedback"]:
                await self.ask(f"신고 {item['feedback_id']}", "GET", f"/admin/v1/feedback/{item['feedback_id']}")
        if ctx.role == "DEPT_MANAGER":
            await self.ask("고를 용어", "GET", "/admin/v1/ontology/requests/concepts")
        return self

    def told(self, doc: str, *but: str) -> list[str]:
        """그 문서의 번호 · 제목 · 글 · 용어의 뜻이 든 응답의 길. `but` 으로 시작하는 길은 뺌. 신고는 못 보는 인용의 조각 번호를 알려 주므로 그 번호만 지우고 봄(19차 2절 2)."""
        cited = f'"chunk_id":"{doc}::v2.0::c001"'
        texts = {path: text.replace(cited, "") if path.startswith("신고") else text for path, text in self.texts.items() if not path.startswith(but or ("없음",))}
        return [path for path, text in texts.items() if doc in text or mark(doc) in text]


async def save(client, key: str, value: dict, version: int = 0, *, actor: str = "company_admin") -> None:
    r = await client.put(f"{POLICIES}/{key}", headers={"x-actor": actor}, json={"version": version, "value": value, "reason": "규칙 시험"})
    assert (r.status_code, r.json().get("sync_details")) == (200, {"app": "synced", "pipe": "synced" if key in PIPE_KEYS else None}), r.text


def visible(raw: dict, name: str) -> set[str]:
    return {doc for doc, (_, level, depts, kind) in DOCS.items() if may_view(raw, PEOPLE[name], {"security_level": level, "allowed_depts": depts, "doc_type": kind})}


def narrow_the_other_two(own=("ADMIN",)) -> tuple[dict, dict]:
    """시스템 관리자를 좁히는 회사가 함께 고칠 설정: 문서 관리와 검수에서도 다른 부서는 C · D급만."""
    out = []
    for key in ("document_permissions", "upload_review_permissions"):
        value = DEFAULTS[key].model_dump(mode="json")
        whole = next(rule for rule in value["rules"] if rule["who"]["roles"] == list(own))
        value["rules"] = [rule for rule in value["rules"] if rule is not whole] + [whole | {"security_levels": ["C", "D"]}, whole | {"scope": "own_dept"}]
        out.append(value)
    return out[0], out[1]


@pytest.mark.parametrize("company", COMPANIES)
def test_a_saved_rule_holds_on_every_path_of_both_apps(monkeypatch, company):
    raw, default = COMPANIES[company], json.loads(pipe_main_default())
    names = sorted(CHANGED[company] | {"admin", "mgr_hr"})

    async def run():
        async with both_apps(monkeypatch) as (owner, client, intake):
            before = {name: (await Asker(owner, client, intake, name).everything()).opened for name in names}
            assert before == {name: visible(default, name) for name in names}
            if company == "시스템 관리자도 다른 부서 B급을 못 봄":
                for key, value in zip(("document_permissions", "upload_review_permissions"), narrow_the_other_two(), strict=True):
                    await save(client, key, value)
            await save(client, KEY, raw)
            for name in names:
                want, me = visible(raw, name), await Asker(owner, client, intake, name).everything()
                assert me.opened == want and (want != before[name]) == (name in CHANGED[company]), name
                assert me.found == want and me.uploadable == want, name
                assert all(me.told(doc) for doc in want), name
                for doc in DOCS.keys() - want:
                    shown = me.told(doc)
                    if PEOPLE[name].role == "ADMIN" and (company != "시스템 관리자도 다른 부서 B급을 못 봄" or doc == "V-HR-A"):  # 못 보는 문서: 관리 목록의 처리 상태만(V-HR-A 는 own_dept 관리 규칙에 듦)
                        shown = me.told(doc, "관리")
                    assert not shown, (name, doc, shown)
            await later.drain()
            why = {r["detail"]["reason"] for r in [{"detail": json.loads(r["d"])} for r in await owner.fetch(
                "SELECT detail_json::text AS d FROM auth_audit_log WHERE action = 'acl_denied' AND detail_json ->> 'doc_id' = 'V-LGL-B'")]}
            assert "dept_forbidden" in why <= {"dept_forbidden", "role_required"}  # role_required 는 볼 수 있지만 올릴 권한이 없는 사람
            assert await owner.fetchval("SELECT count(*) FROM auth_audit_log WHERE action = 'policy_update' AND detail_json ->> 'key' = $1", KEY) == 1
    asyncio.run(run())


def pipe_main_default() -> str:
    return DEFAULTS[KEY].model_dump_json()


def test_a_department_that_does_not_exist_is_refused(monkeypatch):
    """오타가 부서 코드로 저장되면 자기 부서 문서까지 닫힘. 폐지된 부서는 받음(그 부서의 문서가 남아 있음)."""
    async def run():
        async with both_apps(monkeypatch) as (_, client, _):
            async def put(opened, **who):
                value = {"rules": [{"who": {"roles": ["ADMIN"]}, "allowed_depts": "all"}, {"who": {"roles": ["EMPLOYEE"], **who}, "allowed_depts": opened}], "hide_answers_citing_levels": []}
                r = await client.put(f"{POLICIES}/{KEY}", headers={"x-actor": "company_admin"}, json={"version": 0, "value": value, "reason": "규칙 시험"})
                return r.status_code, r.json().get("error", {}).get("field")
            assert await put(["own_dept", "own_depts"]) == (422, "value.rules.1.allowed_depts")
            assert await put(["own_dept"], depts=["HRR"]) == (422, "value.rules.1.who.depts")
            assert await put(["ALL_EMP", "own_dept", "extra_depts", "OLD_DEPT"]) == (200, None)
    asyncio.run(run())


def test_the_narrowed_admin_does_not_read_the_answer_that_carries_the_document(monkeypatch):
    """가릴 등급에 B급을 적지 않으면 원문은 못 여는데 답변으로 읽음. 적으면 가려지고, 볼 수 없게 된 인용은 조각 번호와 부서만."""
    raw = COMPANIES["시스템 관리자도 다른 부서 B급을 못 봄"]

    async def run():
        async with both_apps(monkeypatch) as (owner, client, _):
            fid = await owner.fetchval("SELECT feedback_id FROM answer_feedback WHERE answer_snapshot = $1", f"답변 {mark('V-LGL-B')}")

            async def report() -> tuple:
                body = (await client.get(f"/admin/v1/feedback/{fid}", headers={"x-actor": "admin"})).json()
                return body["answer"], body["cited"][0]["doc_id"], body["cited"][0]["dept_owner"]
            assert await report() == (f"답변 {mark('V-LGL-B')}", None, "LGL")  # 기본값(12-31 사용자): HR ADMIN 은 LGL B급 인용 가림, 답변은 B급 유지(결정 19)
            await save(client, KEY, COMPANIES["한 사람에게만 법무팀"])  # ADMIN 에 all 부여 시 다시 열림
            assert await report() == (f"답변 {mark('V-LGL-B')}", "V-LGL-B", "LGL")
            await save(client, KEY, raw, 1)
            assert await report() == (None, None, "LGL")
    asyncio.run(run())


def test_a_document_closed_by_the_company_is_recorded_when_opened_by_number_in_management(monkeypatch):
    """규칙으로 못 보게 된 문서를 관리의 길에서 번호로 부르면 404 이고 감사에 한 줄. 기본 규칙으로 까닭을 읽으면 볼 수 있는 문서라 남지 않음."""
    async def run():
        async with both_apps(monkeypatch) as (owner, client, _):
            for key, value in zip(("document_permissions", "upload_review_permissions"), narrow_the_other_two(), strict=True):
                await save(client, key, value)
            await save(client, KEY, COMPANIES["시스템 관리자도 다른 부서 B급을 못 봄"])
            for doc in ("V-LGL-B", "V-NONE"):
                assert (await client.get(f"/admin/v1/documents/{doc}", headers={"x-actor": "admin"})).status_code == 404
            await later.drain()
            rows = await owner.fetch("SELECT detail_json ->> 'doc_id' AS doc, detail_json ->> 'via' AS via, detail_json ->> 'reason' AS why FROM auth_audit_log WHERE action = 'acl_denied'")
            assert [tuple(r) for r in rows] == [("V-LGL-B", "review", "dept_forbidden")]
    asyncio.run(run())


def test_a_report_keeps_only_the_numbers_the_company_lets_the_reporter_read(monkeypatch):
    async def run():
        async with both_apps(monkeypatch) as (owner, client, _):
            async def stored() -> list:
                r = await client.post("/api/v1/feedback", headers={"x-actor": "new_hr"}, json={
                    "feedback_type": "error_report", "question": WORDS, "cited_chunk_ids": ["V-HR-B::v2.0::c001", "V-ALL-C::v2.0::c001"]})
                assert r.status_code == 201, r.text
                return await owner.fetchval("SELECT cited_chunk_ids FROM answer_feedback WHERE feedback_id = $1::text::uuid", r.json()["feedback_id"])
            assert await stored() == ["V-HR-B::v2.0::c001", "V-ALL-C::v2.0::c001"]
            await save(client, KEY, COMPANIES["신입은 자기 부서만"])
            assert await stored() == ["V-HR-B::v2.0::c001", None]
    asyncio.run(run())


def test_choosing_a_grade_a_document_is_recorded_for_everyone_who_may_not_see_it(monkeypatch):
    """남의 A급을 골라 물으면 답은 없는 문서와 같고 감사에 한 줄. 모든 부서를 보는 사람(시스템 관리자, 회사가 넓힌 사원)도(서비스 기획서 v2.0 46줄)."""
    widened = {"rules": [{"who": {"roles": ["ADMIN", "EMPLOYEE"]}, "allowed_depts": "all"}], "hide_answers_citing_levels": []}

    async def run():
        async with both_apps(monkeypatch) as (owner, client, _):
            await save(client, KEY, widened)
            for name in ("admin", "emp_fin"):
                replies = [(await client.post("/api/v1/qa/answers", headers={"x-actor": name}, json={"question": WORDS, "doc_ids": [doc]})).json()
                           for doc in ("V-LGL-A", "V-NONE")]
                hidden, missing = (json.dumps({k: v for k, v in r.items() if k != "trace_id"}, sort_keys=True) for r in replies)
                assert hidden == missing, name
            await later.drain()
            rows = await owner.fetch("SELECT actor_user_id AS who, detail_json ->> 'doc_id' AS doc, detail_json ->> 'via' AS via, detail_json ->> 'reason' AS why"
                                     " FROM auth_audit_log WHERE action = 'acl_denied' ORDER BY created_at")
            assert [tuple(r) for r in rows] == [(PEOPLE[name].user_id, "V-LGL-A", "qa_doc_ids", "grade_a_denied") for name in ("admin", "emp_fin")]
    asyncio.run(run())


LEVELS = {"A": "V-HR-A", "B": "V-LGL-B", "C": "V-ALL-C"}
OPEN = "V-HUB-D"  # 두 검수자가 모두 보고, 재무팀 소관이라 재무팀장의 검수 범위에도 드는 인용


def test_a_source_left_out_of_a_report_is_judged_like_a_cited_one(monkeypatch):
    """답변이 보인 근거를 적은 신고와 뺀 신고의 답이 같음: 등급 × 가릴 등급 × 검수자(인사 소속 시스템 관리자는 셋 다 보고, 재무팀장은 못 봄). 설정을 바꾸기 전에 받은 신고도
    그때의 설정으로 봄. 빠진 근거의 번호 · 제목 · 판은 응답에 없음."""
    def rules(hide):
        return {"rules": [{"who": {"roles": ["ADMIN"]}, "allowed_depts": "all"}, {"who": {"roles": ["DEPT_MANAGER", "EMPLOYEE", "NEW_HIRE"]}, "allowed_depts": ["own_dept"]}],
                "hide_answers_citing_levels": hide}

    async def run():
        async with both_apps(monkeypatch) as (owner, client, _):
            await owner.execute("UPDATE document SET dept_owner = 'FIN' WHERE doc_id = $1", OPEN)
            versions = dict(await owner.fetch("SELECT doc_id, current_version_id::text FROM document"))
            made = {}

            async def receive(when: str, who: str) -> None:
                for level, doc in LEVELS.items():
                    trace_id = f"qa-{uuid4().hex}"
                    docs = [{"doc_id": d, "version_id": versions[d], "security_level": DOCS[d][1], "shown": True, "sent": True} for d in (OPEN, doc)]
                    await owner.execute("INSERT INTO auth_audit_log (action, actor_user_id, detail_json) VALUES ('qa_answer', $1, $2::jsonb)", PEOPLE[who].user_id,
                                        json.dumps({"trace_id": trace_id, "answered_at": "2026-12-27T10:00:00.000+09:00", "result": "answered", "llm": "local", "docs": docs}))
                    for cited in ((OPEN, doc), (OPEN,)):
                        r = await client.post("/api/v1/feedback", headers={"x-actor": who}, json={
                            "feedback_type": "error_report", "question": WORDS, "answer": "답변 글", "answer_trace_id": trace_id, "cited_chunk_ids": [f"{d}::v2.0::c001" for d in cited]})
                        assert r.status_code == 201, r.text
                        made[when, level, len(cited) == 2] = r.json()["feedback_id"]

            async def denials() -> list:
                await later.drain()
                rows = await owner.fetch("SELECT detail_json ->> 'doc_id' AS doc, detail_json ->> 'reason' AS why, detail_json ->> 'doc_version' AS tag FROM auth_audit_log"
                                         " WHERE action = 'acl_denied' AND detail_json ->> 'via' = 'feedback' ORDER BY created_at, log_id")
                return [tuple(r) for r in rows]

            await receive("앞", "new_hr")
            # 이 시험은 "볼 수 있는 검수자(admin)"와 "못 보는 검수자(mgr_fin)"를 견주므로 ADMIN 에 자기 부서 A급을 명시적으로 열어 둠
            roles_with_a = json.loads(DEFAULTS["roles"].model_dump_json())
            roles_with_a["roles"]["ADMIN"]["grade_a"] = ["own_dept"]
            await save(client, "roles", roles_with_a)
            for version, hide in enumerate(([], ["B"], ["C"], ["B", "C"], [])):
                await save(client, KEY, rules(hide), version)
                if hide == ["C"]:
                    await receive("C급을 가릴 때", "emp_lgl")
                for reviewer in ("admin", "mgr_fin"):
                    listed = {f["feedback_id"]: json.dumps(f, ensure_ascii=False) for f in (await client.get("/admin/v1/feedback", headers={"x-actor": reviewer})).json()["feedback"]}
                    for (when, level, cited), feedback_id in made.items():
                        doc, where = LEVELS[level], (hide, reviewer, when, level, cited)
                        already = len(await denials())
                        r = await client.get(f"/admin/v1/feedback/{feedback_id}", headers={"x-actor": reviewer})
                        assert r.status_code == 200, where
                        hidden = reviewer == "mgr_fin" and (level == "A" or level in hide)
                        assert r.json()["answer"] == (None if hidden else "답변 글"), where
                        assert (await denials())[already:] == ([] if reviewer == "admin" else [(doc, "grade_a_denied" if level == "A" else "dept_forbidden", None)]), where
                        if not cited:
                            for text in (r.text, listed[feedback_id]):
                                assert not [leak for leak in (doc, versions[doc], mark(doc)) if leak in text], where
                                assert OPEN in text

            # Golden QA: 볼 수 있는 시스템 관리자에게도 A · B급이 빠진 신고는 후보가 아님. C급이 빠진 신고는 되고, 기대 근거에 빠진 문서가 없음
            for level, status in {"A": 409, "B": 409, "C": 200}.items():
                r = await client.patch(f"/admin/v1/feedback/{made['앞', level, False]}", headers={"x-actor": "admin"}, json={"is_golden_candidate": True})
                assert r.status_code == status and LEVELS[level] not in r.text, r.text
            await owner.execute("UPDATE answer_feedback SET is_golden_candidate = TRUE, golden_candidate_at = NOW() WHERE feedback_id = ANY($1::text[]::uuid[])",
                                [made["앞", level, False] for level in "AB"])
            cases = (await client.get("/admin/v1/feedback/golden-candidates/export", headers={"x-actor": "admin"})).json()["cases"]
            assert [(case["source_feedback_id"], case["expected_doc_ids"]) for case in cases] == [(made["앞", "C", False], [OPEN])]
    asyncio.run(run())


def test_the_dictionary_and_audit_screens_close_only_with_their_own_setting(monkeypatch):
    """사전 화면은 요청자의 보기 범위(`who.view`)로 못 보는 B급 출처 개념 · 후보를 숨김(12-31 사용자, 고칠 것 5번). 감사 조회는 `admin_features.audit_logs` 로 닫힘."""
    doc, head, day = "V-LGL-B", {"x-actor": "admin"}, today_kst().isoformat()
    screens = {"사전 관리 목록": "/admin/v1/ontology/concepts", "사전 후보": "/admin/v1/ontology/candidates",
               "감사 조회": f"/admin/v1/audit-logs?from={day}&to={day}&action=dict_update"}

    async def run():
        async with both_apps(monkeypatch) as (owner, client, _):
            await apply_increment(owner, "20261221_01_rag_app_feedback_ontology_update")
            changed = await client.patch(f"/admin/v1/ontology/concepts/CON-{doc}", headers={"x-actor": "company_admin"}, json={"description": f"고친 뜻 {mark(doc)}"})
            asked = await client.post("/admin/v1/ontology/requests", headers={"x-actor": "mgr_lgl"}, json={"op": "update", "concept_id": f"CON-{doc}", "values": {"synonyms": ["다른말"]}, "reason": "고침"})
            assert (changed.status_code, asked.status_code) == (200, 201), (changed.text, asked.text)
            for key, value in zip(("document_permissions", "upload_review_permissions"), narrow_the_other_two(), strict=True):
                await save(client, key, value)
            await save(client, KEY, COMPANIES["시스템 관리자도 다른 부서 B급을 못 봄"])
            await later.drain()
            replies = {name: await client.get(url, headers=head) for name, url in screens.items()}
            assert {name: (r.status_code, f"CON-{doc}" in r.text) for name, r in replies.items()} == {
                "사전 관리 목록": (200, False), "사전 후보": (200, False), "감사 조회": (200, True)}
            found = await client.post("/api/v1/search/documents", headers=head, json={"query": term(doc)})
            assert found.json()["term_cards"] == [] and mark(doc) not in found.text

            features = json.loads(DEFAULTS["admin_features"].model_dump_json()) | {"ontology": {"roles": []}, "audit_logs": {"roles": []}}
            r = await client.put(f"{POLICIES}/admin_features", headers=head, json={"version": 0, "value": features, "reason": "규칙 시험"})
            assert r.status_code == 200, r.text
            assert {name: (await client.get(url, headers=head)).status_code for name, url in screens.items()} == dict.fromkeys(screens, 403)
    asyncio.run(run())


def test_direct_hire_admin_gets_no_department_title_or_search_match(monkeypatch):
    async def sign_in(request):
        ctx = await _sign_in(request)
        return ctx.model_copy(update={"system_admin": ctx.role == "ADMIN"})

    async def run():
        async with both_apps(monkeypatch, sign_in) as (_, client, _intake):
            headers = {"x-actor": "admin"}
            found = await client.post("/api/v1/search/documents", headers=headers, json={"query": WORDS, "limit": 20})
            assert found.status_code == 200 and "V-ALL-C" in found.text
            for key in ("V-HR-A", "V-HR-B", "V-FIN-B"):
                assert key not in found.text
                detail = await client.get(f"/api/v1/documents/{key}", headers=headers)
                assert detail.status_code == 404 and key not in detail.text
            admin = await client.get("/admin/v1/documents", headers=headers, params={"q": "V-HR-B"})
            assert admin.status_code == 403 and "V-HR-B" not in admin.text

    asyncio.run(run())


def test_default_admin_and_employee_block_own_dept_grade_a_across_all_paths(monkeypatch):
    """HR 소속 기본 ADMIN · EMPLOYEE 모두 HR 전용 A급의 목록·원문·이전 판·검색·답변·인용에서 차단되고,
    관리 목록·상세에서도 열람권 없는 문서의 원제목이 숨겨지며 제목 검색(q)에도 일치하지 않음.
    같은 부서 B급·공개 문서·명시적 허용·COMPANY_ADMIN 은 기존 동작과 처리 상태 확인을 유지함."""
    title_hr_a, title_fin_b = "고유기밀제목_HR_A_9182", "고유재무제목_FIN_B_7364"

    async def run():
        async with both_apps(monkeypatch) as (owner, client, intake):
            await owner.execute("UPDATE document SET title = $1 WHERE doc_id = 'V-HR-A'", title_hr_a)
            await owner.execute("UPDATE document SET title = $1 WHERE doc_id = 'V-FIN-B'", title_fin_b)
            admin = await Asker(owner, client, intake, "admin").everything()
            staff = await Asker(owner, client, intake, "emp_hr").everything()
            chief = await Asker(owner, client, intake, "company_admin").everything()
            expected_base = {"V-HR-B", "V-ALL-C", "V-ALL-R", "V-HUB-D"}
            for me, skip_a, skip_b in ((admin, ("관리",), ("관리", "신고")), (staff, (), ())):
                assert me.opened == expected_base and me.found == expected_base, me.name
                assert "V-HR-A" not in me.opened and "V-HR-A" not in me.found and "V-HR-A" not in me.uploadable
                assert me.told("V-HR-A", *skip_a) == [], (me.name, me.told("V-HR-A", *skip_a))
                assert me.told("V-FIN-B", *skip_b) == [], (me.name, me.told("V-FIN-B", *skip_b))
                for doc in ("V-HR-B", "V-ALL-C", "V-HUB-D"):
                    assert me.told(doc), (me.name, doc)
            # 기본 ADMIN 의 관리 목록·상세: 열람권 없는 문서(V-HR-A · V-FIN-B)는 처리 상태만 보이고 원제목은 null + 응답 어디에도 원제목 없음
            for secret in (title_hr_a, title_fin_b):
                assert all(secret not in text for text in admin.texts.values()), secret
            admin_list = {d["doc_id"]: d for d in json.loads(admin.texts["관리 목록"])["documents"]}
            assert (admin_list["V-HR-A"]["title"], admin_list["V-HR-A"]["state"]) == (None, "published")
            assert (admin_list["V-FIN-B"]["title"], admin_list["V-FIN-B"]["state"]) == (None, "published")
            assert admin_list["V-HR-B"]["title"] == "V-HR-B 규정"
            for doc in ("V-HR-A", "V-FIN-B"):
                detail = json.loads(admin.texts[f"관리 상세 {doc}"])
                assert detail["title"] is None and detail["state"] == "published" and len(detail["versions"]) == 2
            # 기본 ADMIN 의 제목 검색(q): 열람권 없는 문서의 고유 제목으로는 0건, doc_id 검색과 볼 수 있는 문서 제목 검색은 유지
            for secret in (title_hr_a, title_fin_b):
                r = await client.get("/admin/v1/documents", headers={"x-actor": "admin"}, params={"q": secret})
                assert r.status_code == 200 and r.json()["documents"] == [], (secret, r.text)
            for doc in ("V-HR-A", "V-FIN-B"):
                r = await client.get("/admin/v1/documents", headers={"x-actor": "admin"}, params={"q": doc})
                assert r.status_code == 200 and [(d["doc_id"], d["title"], d["state"]) for d in r.json()["documents"]] == [(doc, None, "published")]
            r_hr_b = await client.get("/admin/v1/documents", headers={"x-actor": "admin"}, params={"q": "V-HR-B 규정"})
            assert [d["doc_id"] for d in r_hr_b.json()["documents"]] == ["V-HR-B"]
            # COMPANY_ADMIN 은 원제목 조회·검색·처리 상태 모두 정상
            assert chief.opened == set(DOCS) and chief.found == set(DOCS)
            chief_list = {d["doc_id"]: d for d in json.loads(chief.texts["관리 목록"])["documents"]}
            assert (chief_list["V-HR-A"]["title"], chief_list["V-FIN-B"]["title"]) == (title_hr_a, title_fin_b)
            for doc, secret in (("V-HR-A", title_hr_a), ("V-FIN-B", title_fin_b)):
                r = await client.get("/admin/v1/documents", headers={"x-actor": "company_admin"}, params={"q": secret})
                assert [(d["doc_id"], d["title"]) for d in r.json()["documents"]] == [(doc, secret)]
            # 회사가 명시적으로 ADMIN 에 자기 부서 A급을 주면 HR A급 원제목·검색만 열리고 FIN B급은 여전히 가려짐
            roles_with_a = json.loads(DEFAULTS["roles"].model_dump_json())
            roles_with_a["roles"]["ADMIN"]["grade_a"] = ["own_dept"]
            await save(client, "roles", roles_with_a)
            admin_opened = await Asker(owner, client, intake, "admin").everything()
            staff_still = await Asker(owner, client, intake, "emp_hr").everything()
            assert admin_opened.opened == expected_base | {"V-HR-A"} and admin_opened.found == expected_base | {"V-HR-A"}
            assert admin_opened.told("V-LGL-A", "관리") == [] and admin_opened.told("V-FIN-B", "관리", "신고") == []
            assert staff_still.opened == expected_base and staff_still.told("V-HR-A") == []
            opened_list = {d["doc_id"]: d for d in json.loads(admin_opened.texts["관리 목록"])["documents"]}
            assert (opened_list["V-HR-A"]["title"], opened_list["V-FIN-B"]["title"]) == (title_hr_a, None)
            r_a = await client.get("/admin/v1/documents", headers={"x-actor": "admin"}, params={"q": title_hr_a})
            r_b = await client.get("/admin/v1/documents", headers={"x-actor": "admin"}, params={"q": title_fin_b})
            assert [d["doc_id"] for d in r_a.json()["documents"]] == ["V-HR-A"] and r_b.json()["documents"] == []
            # 회사가 명시적으로 ADMIN 에 all 을 주면 FIN B급 원제목·검색도 열림
            all_views = {"rules": [{"who": {"roles": ["ADMIN"]}, "allowed_depts": "all"}], "hide_answers_citing_levels": []}
            await save(client, KEY, all_views)
            r_b_open = await client.get("/admin/v1/documents", headers={"x-actor": "admin"}, params={"q": title_fin_b})
            assert [(d["doc_id"], d["title"], d["state"]) for d in r_b_open.json()["documents"]] == [("V-FIN-B", title_fin_b, "published")]
    asyncio.run(run())
