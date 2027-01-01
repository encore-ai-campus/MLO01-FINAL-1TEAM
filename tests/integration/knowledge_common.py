"""지식 관계와 충돌 쌍 시험의 공용: 실제 PG 와 `rag_app` · `rag_pipeline` 계정, 메모리 저장소로 도는 진짜 워커, 요청마다 이름으로 들어오는 사람."""
import hashlib
import json
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID, uuid4, uuid5

from fakes import real_tokenizer_path, settings_snapshot
from fastapi import Request
from storage_fakes import MemoryOriginalStore
from test_api_documents_admin import _ctx, _make_app
from test_api_rate_limits import http, isolated_db, role_pool
from test_pipeline_management import prepare
from test_pipeline_worker import CountingEmbedder

from rag_api.audit import later
from rag_api.knowledge_engine import term_stats
from rag_api.settings import departments
from rag_pipeline.ingestion import Job
from rag_pipeline.intake_store import PgIntake, Reservation
from rag_pipeline.worker import Worker
from rag_shared.auth_context import get_auth_context
from rag_shared.embed_tokens import load_tokenizer
from rag_shared.tokenize import load_dictionary
from readers import default_reader
from integration_common import apply_increment, intake_basis

# 이름 → (역할, 주 부서, 겸직)
PEOPLE = {"company_admin": ("COMPANY_ADMIN", "COMMON", ()), "admin": ("ADMIN", "COMMON", ()), "hr": ("DEPT_MANAGER", "HR", ()), "fin": ("DEPT_MANAGER", "FIN", ()),
          "sls": ("DEPT_MANAGER", "SLS", ()), "cx": ("DEPT_MANAGER", "CX", ()), "common": ("DEPT_MANAGER", "COMMON", ()), "emp": ("EMPLOYEE", "SLS", ()),
          "both": ("EMPLOYEE", "SLS", ("CX",))}
CONFLICTS, RELATIONS, DOCUMENTS = "/admin/v1/conflicts", "/admin/v1/ontology/relations", "/admin/v1/documents"
WHOLE = {"C": ["ALL_EMP"], "D": ["PUBLIC"]}


def uid(name: str) -> UUID:
    return uuid5(UUID(int=7), name)


def text_of(doc_id, *, title=None, dept="FIN", allowed=("ALL_EMP",), body="## 제1조 (목적)\n목적을 정한다.\n", start="2026-01-01", extra="", doc_type="official_policy", pack="it_service") -> str:
    return (f'---\ndoc_id: {doc_id}\ntitle: "{title or doc_id + " 규정"}"\ndoc_type: {doc_type}\nsource_tier: 1\nknowledge_pack: {pack}\n'
            f'dept_owner: {dept}\nallowed_depts: [{", ".join(allowed)}]\neffective_from: "{start}"\n{extra}---\n# {title or doc_id}\n\n{body}')


@dataclass
class World:
    owner: Any
    pipe: Any
    app: Any
    client: Any
    worker: Worker
    files: MemoryOriginalStore
    lent: dict  # 사람 → 한시로 열린 부서(`resolve_auth_context` 가 채우는 값)
    unknown: set = field(default_factory=set)  # 범위를 적지 않은 옛 접수로 올리는 사람
    used: dict = field(default_factory=dict)  # 문서 → 마지막으로 올린 것(새 판을 올릴 때 바꾸지 않은 값)

    async def call(self, actor, method, path, body=None, **params):
        r = await self.client.request(method, path, headers={"x-actor": actor}, params=params or None, **({"json": body} if body is not None else {}))
        return r.status_code, r.json()

    async def refused(self, actor, method, path, body=None) -> tuple:
        """(상태, 까닭이나 칸이나 코드)."""
        status, out = await self.call(actor, method, path, body)
        error = out["error"]
        return status, error.get("detail", {}).get("reason") or error.get("field") or error["code"]

    def view_of(self, name: str):
        """접수 API 가 적는 것: 이 사람이 지금 볼 수 있는 범위."""
        if name in self.unknown:
            return None
        role, dept, extra = PEOPLE[name]
        ctx = _ctx(uid(name), role, dept, extra=extra).model_copy(update={"granted_depts": list(self.lent.get(name, ()))})
        return default_reader(ctx).reads

    async def queue(self, doc_id, *, uploader="company_admin", review=False, **changes) -> str:
        self.used[doc_id] = values = self.used.get(doc_id, {}) | changes
        data = text_of(doc_id, **values).encode()
        job = Job(str(uuid4()), str(uid(uploader)), doc_id, f"s3://raw/{doc_id}.md", None, hashlib.sha256(data).hexdigest(), str(uuid4()), trace_id="adm-" + "0" * 32,
                  requires_review=review)
        basis = await intake_basis(self.owner, job.uploader, doc_id)
        async with PgIntake(self.pipe).upload_session(job.job_id) as session:
            await session.reserve(job.job_id, doc_id, uploader=job.uploader, new_doc=False, trace_id=job.trace_id,
                                  reservation=Reservation(job.intake_id, "official_policy", job.warnings, requires_review=review, uploader_view=self.view_of(uploader), **basis))
            await session.prepare_put(job.job_id, job.sha256, len(data))
            ref = self.files.put(doc_id, data, intake_id=job.intake_id, uploaded_by=job.uploader)
            job.object_uri, job.object_version = ref.uri, ref.version_id
            await session.record_intake(job, source_type="official_policy", detail={"intake_id": job.intake_id}, ip=None)
        return job.job_id

    async def run(self) -> None:
        async with self.pipe.acquire() as conn:
            assert await conn.fetchval("SELECT session_user") == "rag_pipeline"
            assert await self.worker.run_once(conn)

    async def publish(self, doc_id, **changes) -> str:
        """워커로 올림. 새 판의 번호."""
        job = await self.queue(doc_id, **changes)
        await self.run()
        row = await self.owner.fetchrow("SELECT outcome, result_code, version_id FROM pipeline_job_result WHERE job_id = $1", UUID(job))
        assert row["outcome"] == "done", dict(row)
        return str(row["version_id"])

    async def access(self, doc_id, level, *depts, actor="company_admin") -> None:
        status, out = await self.call(actor, "PATCH", f"{DOCUMENTS}/{doc_id}/acl", {"security_level": level, "allowed_depts": list(depts) or WHOLE[level]})
        assert status == 200, out

    async def rows(self, *docs) -> list[tuple]:
        """이 문서들이 출처인 관계: (종류, 상대, 상태, 켜짐). 지금 판의 것과 손으로 등록한 것만."""
        return [tuple(r) for r in await self.owner.fetch(
            "SELECT relation_type, CASE WHEN subject_key = source_doc_id THEN object_key ELSE subject_key END, k.status, k.is_active FROM knowledge_assertion k JOIN document d ON d.doc_id = k.source_doc_id"
            " WHERE k.source_doc_id = ANY($1::text[]) AND (evidence_version_id IS NULL OR evidence_version_id = d.current_version_id) ORDER BY source_doc_id, 1, 2, k.created_at", list(docs))]

    async def tasks(self, target_type) -> list[tuple]:
        return [tuple(r) for r in await self.owner.fetch("SELECT target_id, status, reason FROM review_task WHERE task_type = 'knowledge_candidate' AND target_type = $1 ORDER BY created_at, status DESC", target_type)]

    async def audits(self, *actions) -> list[dict]:
        await later.drain()
        return [{"action": r["action"], "actor": r["actor_user_id"], **json.loads(r["d"])} for r in await self.owner.fetch(
            "SELECT action, actor_user_id, detail_json::text AS d FROM auth_audit_log WHERE action = ANY($1::text[]) ORDER BY created_at, log_id", list(actions))]

    async def denied(self) -> list[tuple]:
        """남은 `acl_denied`: (사람, 문서, 까닭). 읽고 나면 비움."""
        found = await self.audits("acl_denied")
        assert all(a["via"] == "knowledge" and a["actor_role"] and a["trace_id"] for a in found), found
        await self.owner.execute("ALTER TABLE auth_audit_log DISABLE TRIGGER USER; DELETE FROM auth_audit_log WHERE action = 'acl_denied'; ALTER TABLE auth_audit_log ENABLE TRIGGER USER")
        return sorted((next(name for name in PEOPLE if uid(name) == a["actor"]), a["doc_id"], a["reason"]) for a in found)

    def set(self, **policies) -> None:
        """재시작 없이 바뀐 설정."""
        self.app.state.settings_snapshot = settings_snapshot(departments=self.app.state.settings_snapshot.departments, qa_departments=self.app.state.settings_snapshot.qa_departments, **policies)

    async def register(self, *doc_ids, actor="company_admin", **body) -> str:
        status, out = await self.call(actor, "POST", CONFLICTS, {"doc_ids": list(doc_ids), **body})
        assert status == 201, out
        return out["conflict_id"]


@asynccontextmanager
async def world():
    async with isolated_db() as db, role_pool(db, "rag_pipeline", max_size=4) as pipe, role_pool(db, "rag_app") as pool:
        await prepare(db.owner)
        for name in ("20261209_01_review_task_update_grant", "20261209_02_pipeline_job_result_select_grant", "20261221_01_rag_app_feedback_ontology_update"):
            await apply_increment(db.owner, name)
        for name, (role, dept, extra) in PEOPLE.items():
            await db.owner.execute("INSERT INTO account_role (role_id) VALUES ($1) ON CONFLICT DO NOTHING", role.lower())
            await db.owner.execute("INSERT INTO user_account (user_id, login_id, name, requested_dept_code, dept_code, extra_depts, role, status, approved_at)"
                                   " VALUES ($1, $2, $2, $3, $3, $4, $5, 'active', now())", uid(name), f"k-{name}", dept, list(extra), role.lower())
        app = _make_app(pool)
        names, qa = await departments.load(db.owner, "it_service")
        app.state.settings_snapshot = settings_snapshot(departments=names, qa_departments=qa)

        lent: dict[str, tuple[str, ...]] = {}

        async def sign_in(request: Request):
            name = request.headers["x-actor"]
            role, dept, extra = PEOPLE[name]
            return _ctx(uid(name), role, dept, extra=extra).model_copy(update={"granted_depts": list(lent.get(name, ()))})
        app.dependency_overrides[get_auth_context] = sign_in
        load_dictionary([], "시험")  # 서버는 뜰 때 읽음
        term_stats._current = term_stats.TermStats(0, {})  # 서버는 뜰 때와 5분마다 읽음. 여기서는 낱말의 무게가 모두 같음
        files = MemoryOriginalStore()
        worker = Worker(pipe, files, CountingEmbedder(), load_tokenizer(real_tokenizer_path()))
        async with http(app) as client:
            yield World(db.owner, pipe, app, client, worker, files, lent)
