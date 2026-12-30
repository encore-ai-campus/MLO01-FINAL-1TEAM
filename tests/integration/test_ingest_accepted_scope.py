"""접수 때 확정한 열람 범위 보존(#161 리뷰): 실제 개정 업로드 → 작업 대기 중 ADMIN 열람 값 변경 → 워커 처리.

실권한 PG 17 + RustFS(꼴 test_document_workflow_e2e.py). 수동 검수는 FIN 부서 관리자 업로드 → ADMIN 승인,
바로 게시는 ADMIN 업로드(그렇게 정한 회사, `ADMIN_PUBLISHES`). 넓어지면 failed DATA:ACL_CHANGED · 대기 판 없음 · 문서 ACL 그대로, 같음 · 순서만 다름 · 좁아짐은 진행.
"""
import asyncio
import contextlib
import uuid
from types import SimpleNamespace

import openai
from company_rules import ADMIN_PUBLISHES
from fastapi import Request
from test_api_documents_admin import ADMIN_UID, DOCS, _as, _ctx
from test_api_documents_approval_scope import _app as _api_app
from test_api_rate_limits import FIN, HR, http, isolated_db, role_pool
from test_document_workflow_e2e import UPLOAD, _make_pipe_app, _md, _prepare_both, tokenizer  # noqa: F401 (tokenizer 고정물)
from test_ingest_reservation_recovery import rustfs
from test_pipeline_management import one, versions
from test_pipeline_worker import CountingEmbedder

from rag_pipeline import worker
from rag_pipeline.storage import S3OriginalStore
from rag_shared.auth_context import get_auth_context

CONTEXTS = {
    "admin": _ctx(ADMIN_UID, "ADMIN", "COMMON"),
    "fin_admin": _ctx(ADMIN_UID, "ADMIN", "FIN"),  # A급 FIN 문서는 열람 부서에 든 ADMIN 만 다룸
    "fin_mgr": _ctx(FIN, "DEPT_MANAGER", "FIN"),
    "fin_emp": _ctx(FIN, "EMPLOYEE", "FIN"),
    "hr_emp": _ctx(HR, "EMPLOYEE", "HR"),
}


def _head(did: str, allowed: str, level: str | None, word: str, start: str = "2026-12-10") -> str:
    """FIN 소관 ojt_guide. `level=None` 이면 등급 줄을 빼서 올림(문서 등급을 이어받음)."""
    text = _md(did, title="접수 범위", dept="FIN", allowed=allowed, level=level or "B", start=start,
               body=f"## 제1조 (안내)\n{word}{did.replace('-', '')} 내용\n")
    return text if level else text.replace("security_level: B\n", "")


@contextlib.asynccontextmanager
async def _env(s3, raw, tok, embedder=None):
    async with isolated_db() as db, role_pool(db, "rag_pipeline", max_size=3) as pipe_pool, role_pool(db, "rag_app") as app_pool:
        await _prepare_both(db.owner)

        async def auth(request: Request):
            return CONTEXTS[request.headers.get("x-actor", "admin")]

        pipe_app = _make_pipe_app(pipe_pool, s3, raw, CONTEXTS, ADMIN_PUBLISHES)
        api_app = _api_app(app_pool)
        api_app.dependency_overrides[get_auth_context] = auth
        async with http(pipe_app) as pclient, http(api_app) as aclient:
            env = SimpleNamespace(owner=db.owner, pool=pipe_pool, pc=pclient, ac=aclient,
                                  w=worker.Worker(pipe_pool, S3OriginalStore(s3, raw), embedder or CountingEmbedder(), tok))

            async def upload(actor, text, did=None):
                data = {"mode": "new_version", "doc_id": did} if did else {"mode": "new"}
                r = await pclient.post(UPLOAD, data=data, files={"file": ("d.md", text.encode(), "text/markdown")},
                                       headers=_as(actor))
                assert r.status_code == 202, r.text
                who = CONTEXTS[actor]  # 워커가 올린 사람을 계정 표에서 다시 읽음
                await db.owner.execute("UPDATE user_account SET role = lower($2), dept_code = $3 WHERE user_id = $1", who.user_id, who.role, who.dept_code)
                return r.json()["job_id"]

            async def seed(did, allowed, level="B", actor="admin"):
                """현행 v1.0(옛 문구). ADMIN 바로 게시."""
                await upload(actor, _head(did, allowed, level, "옛문구"))
                await one(env.w, pipe_pool)
                assert (await versions(db.owner, did))["v1.0"]["version_status"] == "active"

            async def revise(actor, did, allowed, level="B"):
                """개정본(새 문구) 접수. 작업은 아직 대기."""
                return await upload(actor, _head(did, allowed, level, "새문구", start="2026-12-15"), did)

            async def patch(did, level, depts, actor="admin"):
                r = await aclient.patch(f"{DOCS}/{did}/acl", headers=_as(actor),
                                        json={"security_level": level, "allowed_depts": depts})
                assert r.status_code == 200, r.text

            async def status(job_id, actor="admin"):
                await one(env.w, pipe_pool)
                st = (await pclient.get(f"{UPLOAD}/{job_id}", headers=_as(actor))).json()
                return st["status"], st["errors"]

            async def approve(did, actor="admin"):
                vid = (await versions(db.owner, did))["v1.1"]["version_id"]
                r = await aclient.post(f"{DOCS}/{did}/versions/{vid}/approve", headers=_as(actor))
                assert r.status_code == 202, r.text
                await one(env.w, pipe_pool)
                st = (await aclient.get(r.json()["status_url"], headers=_as(actor))).json()
                return st["state"], st["result_code"]

            async def reads(did, actor):
                """(상세 상태, 상세에 새 문구, 상세에 옛 문구, 검색 미리보기에 새 문구) — 실제 상세 · 검색 호출."""
                key, h = did.replace("-", ""), _as(actor)
                doc = await aclient.get(f"/api/v1/documents/{did}", headers=h)
                found = await aclient.post("/api/v1/search/documents", json={"query": f"새문구{key}", "limit": 30}, headers=h)
                assert found.status_code == 200, found.text
                return doc.status_code, f"새문구{key}" in doc.text, f"옛문구{key}" in doc.text, f"새문구{key}" in found.text

            async def doc_acl(did):
                row = await db.owner.fetchrow("SELECT security_level, allowed_depts, current_version_id FROM document"
                                              " WHERE doc_id = $1", did)
                return row["security_level"], list(row["allowed_depts"]), row["current_version_id"]

            env.__dict__.update(upload=upload, seed=seed, revise=revise, patch=patch, status=status, approve=approve,
                                reads=reads, doc_acl=doc_acl)
            yield env


def _run(go):
    with rustfs() as fixture:
        asyncio.run(go(*fixture))


def test_manual_review_widened_after_intake_fails_and_keeps_current_version(tokenizer):
    """부서 확대(FIN → FIN,HR): failed DATA:ACL_CHANGED, 대기 판 없음, 현행 판 · 넓힌 열람 값 그대로, HR 에 새 문구 없음."""
    async def go(s3, raw):
        async with _env(s3, raw, tokenizer) as e:
            did = "IT-FIN-941"
            await e.seed(did, "FIN")
            cur = (await e.doc_acl(did))[2]
            job = await e.revise("fin_mgr", did, "FIN")
            assert await e.owner.fetchrow("SELECT accepted_security_level, accepted_allowed_depts FROM pipeline_job"
                                          " WHERE job_id = $1", uuid.UUID(job)) == ("B", ["FIN"])
            await e.patch(did, "B", ["FIN", "HR"])
            assert await e.status(job) == ("failed", ["DATA:ACL_CHANGED"])
            assert set(await versions(e.owner, did)) == {"v1.0"}
            assert await e.doc_acl(did) == ("B", ["FIN", "HR"], cur)  # 문서 ACL 은 되돌리지 않음
            assert await e.reads(did, "hr_emp") == (200, False, True, False)
            assert await e.reads(did, "fin_emp") == (200, False, True, False)
    _run(go)


def test_manual_review_same_reordered_or_narrowed_scope_is_published_to_allowed_depts_only(tokenizer):
    """같음 · 부서 순서만 다름(문서 FIN,HR, 머리말 [HR, FIN]) · 축소(FIN,HR → FIN): 대기 판 → 승인 → done."""
    async def go(s3, raw):
        async with _env(s3, raw, tokenizer) as e:
            same, order, narrow = "IT-FIN-942", "IT-FIN-943", "IT-FIN-944"
            await e.seed(same, "FIN")
            await e.seed(order, "FIN, HR")
            await e.seed(narrow, "FIN, HR")
            assert await e.status(await e.revise("fin_mgr", same, "FIN")) == ("pending_review", [])
            assert await e.status(await e.revise("fin_mgr", order, "HR, FIN")) == ("pending_review", [])
            job = await e.revise("fin_mgr", narrow, "FIN, HR")
            await e.patch(narrow, "B", ["FIN"])
            assert await e.status(job) == ("pending_review", [])
            for did in (same, order, narrow):
                assert await e.approve(did) == ("done", None), did
            assert await e.reads(same, "fin_emp") == (200, True, False, True)
            assert (await e.reads(same, "hr_emp"))[1:] == (False, False, False)
            assert await e.reads(order, "hr_emp") == (200, True, False, True)
            assert await e.reads(narrow, "fin_emp") == (200, True, False, True)
            assert (await e.reads(narrow, "hr_emp"))[1:] == (False, False, False)
    _run(go)


def test_grade_omitted_revision_keeps_the_grade_a_accepted_at_intake(tokenizer):
    """등급 없는 머리말로 A급 FIN 문서 개정: 접수 범위는 그때 문서 등급 A. 대기 중 B 로 넓히면 failed, 안 바꾸면 정상."""
    async def go(s3, raw):
        async with _env(s3, raw, tokenizer) as e:
            wide, keep = "IT-FIN-945", "IT-FIN-946"
            await e.seed(wide, "FIN", level="A", actor="fin_admin")
            await e.seed(keep, "FIN", level="A", actor="fin_admin")
            job = await e.revise("fin_mgr", wide, "FIN", level=None)
            assert await e.owner.fetchval("SELECT accepted_security_level FROM pipeline_job WHERE job_id = $1",
                                          uuid.UUID(job)) == "A"
            await e.patch(wide, "B", ["FIN"], actor="fin_admin")
            assert await e.status(job) == ("failed", ["DATA:ACL_CHANGED"])
            assert set(await versions(e.owner, wide)) == {"v1.0"}
            assert (await e.doc_acl(wide))[:2] == ("B", ["FIN"])
            assert await e.status(await e.revise("fin_mgr", keep, "FIN", level=None), "fin_admin") == ("pending_review", [])
            assert await e.approve(keep, actor="fin_admin") == ("done", None)
            assert (await e.doc_acl(keep))[:2] == ("A", ["FIN"])
    _run(go)


def test_auto_publish_by_admin_gets_the_same_check(tokenizer):
    """바로 게시(ADMIN): 확대면 failed · 현행 판 그대로, 축소면 게시되고 허용 부서만 새 문구."""
    async def go(s3, raw):
        async with _env(s3, raw, tokenizer) as e:
            wide, narrow = "IT-FIN-947", "IT-FIN-948"
            await e.seed(wide, "FIN")
            await e.seed(narrow, "FIN, HR")
            cur = (await e.doc_acl(wide))[2]
            job = await e.revise("admin", wide, "FIN")
            await e.patch(wide, "B", ["FIN", "HR"])
            assert await e.status(job) == ("failed", ["DATA:ACL_CHANGED"])
            assert (await e.doc_acl(wide))[2] == cur and set(await versions(e.owner, wide)) == {"v1.0"}
            assert await e.reads(wide, "hr_emp") == (200, False, True, False)
            job = await e.revise("admin", narrow, "FIN, HR")
            await e.patch(narrow, "B", ["FIN"])
            assert await e.status(job) == ("published", [])
            assert await e.reads(narrow, "fin_emp") == (200, True, False, True)
            assert (await e.reads(narrow, "hr_emp"))[1:] == (False, False, False)
    _run(go)


def test_every_grade_upload_passes_the_strengthened_check(tokenizer):
    """회신 30차 1-1 강화 CHECK(등급 · 부서 짝): A · B · C · D 새 문서(등급 적음 · 부서로 추론)와 등급 없는 새 판(문서 등급
    이어받음)의 접수 범위가 예약 INSERT 를 지나 게시됨."""
    async def go(s3, raw):
        async with _env(s3, raw, tokenizer) as e:
            async def scope(job):
                return tuple(await e.owner.fetchrow("SELECT accepted_security_level, accepted_allowed_depts FROM pipeline_job"
                                                    " WHERE job_id = $1", uuid.UUID(job)))

            cases = (("IT-FIN-951", "FIN", "A", "fin_admin", ("A", ["FIN"])),
                     ("IT-FIN-952", "FIN, HR", "B", "admin", ("B", ["FIN", "HR"])),
                     ("IT-FIN-953", "ALL_EMP", "C", "admin", ("C", ["ALL_EMP"])),
                     ("IT-FIN-954", "PUBLIC", "D", "admin", ("D", ["PUBLIC"])),
                     ("IT-FIN-955", "ALL_EMP", None, "admin", ("C", ["ALL_EMP"])),
                     ("IT-FIN-956", "PUBLIC", None, "admin", ("D", ["PUBLIC"])))
            for did, allowed, level, actor, want in cases:
                job = await e.upload(actor, _head(did, allowed, level, "옛문구"))
                assert await scope(job) == want, did
                await one(e.w, e.pool)
                assert (await e.doc_acl(did))[:2] == want, did
            for did, allowed, _, actor, want in cases[:4]:
                job = await e.revise(actor, did, allowed, level=None)
                assert await scope(job) == want, did
                await one(e.w, e.pool)
                assert (await versions(e.owner, did))["v1.1"]["version_status"] == "active", did
    _run(go)


def test_pre_deploy_job_without_accepted_scope_keeps_old_behavior(tokenizer):
    """접수 범위가 없는 작업(이 고침 배포 전에 예약된 행을 DB 에서 직접 흉내 냄)은 지금처럼 확인 없이 대기 판을 만든다."""
    async def go(s3, raw):
        async with _env(s3, raw, tokenizer) as e:
            did = "IT-FIN-949"
            await e.seed(did, "FIN")
            job = await e.revise("fin_mgr", did, "FIN")
            await e.owner.execute("UPDATE pipeline_job SET accepted_security_level = NULL, accepted_allowed_depts = NULL"
                                  " WHERE job_id = $1", uuid.UUID(job))
            await e.patch(did, "B", ["FIN", "HR"])
            assert await e.status(job) == ("pending_review", [])
    _run(go)


def test_retry_after_temporary_error_keeps_the_accepted_scope(tokenizer):
    """TEMP 오류로 다시 대기에 돌아가도 작업 행의 접수 범위가 남아, 다음 처리에서 같은 판정(failed)."""
    async def go(s3, raw):
        flaky = CountingEmbedder()
        async with _env(s3, raw, tokenizer, embedder=flaky) as e:
            did = "IT-FIN-950"
            await e.seed(did, "FIN")
            job = await e.revise("fin_mgr", did, "FIN")
            await e.patch(did, "B", ["FIN", "HR"])
            flaky.fail_passages = openai.APITimeoutError(request=None)
            assert await e.status(job) == ("accepted", [])
            row = await e.owner.fetchrow("SELECT job_status, attempt_count, accepted_security_level, accepted_allowed_depts"
                                         " FROM pipeline_job WHERE job_id = $1", uuid.UUID(job))
            assert tuple(row) == ("pending", 1, "B", ["FIN"])
            flaky.fail_passages = None
            await e.owner.execute("UPDATE pipeline_job SET next_run_at = now() WHERE job_id = $1", uuid.UUID(job))
            assert await e.status(job) == ("failed", ["DATA:ACL_CHANGED"])
            assert set(await versions(e.owner, did)) == {"v1.0"}
    _run(go)
