"""설정 API 2부 실권한 통합 시험(계획 v0.5 4절 A·C·E · 5절).

실제 PostgreSQL + 실제 `rag_app` · `rag_pipeline` 권한으로 검증:
- 부서 · 공개 OJT 추천 질문 수정, 권한/폐지 부서 404, 이벤트 로그 `ojt_update` 한 줄씩(정책 설정화 계획 1.5), 운영 로그 질문 원문 · 사용자 ID 미기록, 다중 워커 반영(OJT 보기 · QA suggested_questions)
- 업무 팩 전환: 유효성 422, 무변경 200(감사 0건), 평가 게이트(없음 · DB NOW() 14일 초과 · NULL/qa · 미달 · retrieval 단독 · 보안 위반 절대 차단 · enforce=true),
  강제 전환 사유 공용 `check_reason`(치명 PII 400 · 연락처 마스킹 `WARN:PII_IN_REASON`), 감사 실패 롤백, `FOR UPDATE` 동시 직렬화
- APP ↔ PIPE 실제 `rag_pipeline` (`department(dept_code, is_active)` 열 제한) 내부 HTTP 동기화(`reload`/`probe`, `synced`/`stale`/`unreachable`, DB 비롤백),
  5초(시험 0.1s) 폴링 수렴, 요청 중 팩 전환 503 없음, 재시작 유지, `ACTIVE_PACKS` 무시 경고 1회, `system_setting('active_packs')` 누락 기동 실패, 원격 LLM 정책 재점검 경고
"""
import asyncio
import contextlib
import json
import logging
import secrets
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID

import httpx
import pytest
from fakes import tiny_tokenizer_path, tiny_tokenizer_sha256
from test_api_rate_limits import NOW, http, isolated_db

from rag_api import main as api_main
from rag_api.adapters.rest import admin_settings, deps
from rag_api.settings.pipe_sync import PipeSyncClient
from rag_pipeline import internal_sync, main as pipe_main
from rag_shared import audit
from rag_shared.auth_context import AuthContext

ADMIN_ID = UUID("00000000-0000-0000-0000-000000000901")
MGR_ID = UUID("00000000-0000-0000-0000-000000000902")
EMP_ID = UUID("00000000-0000-0000-0000-000000000903")
CHIEF_ID = UUID("00000000-0000-0000-0000-000000000904")
SYNC_TOKEN = "integration-pipe-sync-token-secret-42"
WEB_ORIGIN = "https://web.test"

DEPT_OJT_URL = "/admin/v1/departments/{dept}/ojt-questions"
PUBLIC_OJT_URL = "/admin/v1/ojt/public-questions"
MANAGED_OJT_URL = "/admin/v1/ojt/questions"
OJT_VIEW_URL = "/api/v1/ojt/questions"
QA_URL = "/api/v1/qa/answers"
PACKS_URL = "/admin/v1/packs"
PACK_ACTIVE_URL = "/admin/v1/packs/active"
FEEDBACK_URL = "/api/v1/feedback"


def _actor_ctx(actor: str, active_pack: str) -> AuthContext:
    base = {"active_pack": active_pack, "snapshot_at": NOW}
    if actor == "anonymous":
        return AuthContext(principal_type="anonymous", **base)
    if actor == "company_admin":
        return AuthContext(principal_type="user", user_id=CHIEF_ID, status="ACTIVE", role="COMPANY_ADMIN", dept_code="FIN", **base)
    if actor == "admin":
        return AuthContext(principal_type="user", user_id=ADMIN_ID, status="ACTIVE", role="ADMIN", dept_code="FIN", **base)
    if actor == "dept_manager_fin":
        return AuthContext(
            principal_type="user", user_id=MGR_ID, status="ACTIVE", role="DEPT_MANAGER", dept_code="FIN", **base,
        )
    if actor == "dept_manager_none":
        return AuthContext(principal_type="user", user_id=MGR_ID, status="ACTIVE", role="DEPT_MANAGER", dept_code=None, **base)
    if actor == "dept_manager_old":
        return AuthContext(principal_type="user", user_id=MGR_ID, status="ACTIVE", role="DEPT_MANAGER", dept_code="OLD_DEPT", **base)
    if actor == "new_hire_fin":
        return AuthContext(principal_type="user", user_id=EMP_ID, status="ACTIVE", role="NEW_HIRE", dept_code="FIN", **base)
    if actor == "employee_fin":
        return AuthContext(
            principal_type="user", user_id=EMP_ID, status="ACTIVE", role="EMPLOYEE", dept_code="FIN", **base,
        )
    if actor == "pending":
        return AuthContext(principal_type="user", user_id=EMP_ID, status="PENDING", role=None, dept_code=None, **base)
    raise AssertionError(actor)


async def _seed_base(owner) -> None:
    await owner.execute("""
        GRANT SELECT ON department, ontology_concept, chunk, document_version, document,
                        law_reference, law_chunk, knowledge_assertion TO rag_app;
        GRANT INSERT (action, actor_user_id, target_user_id, detail_json, ip_address),
              SELECT (log_id) ON auth_audit_log TO rag_app;
        GRANT INSERT ON answer_feedback TO rag_app;
        GRANT SELECT (dept_code, is_active) ON department TO rag_pipeline;
        GRANT SELECT ON document, document_version, chunk, ontology_concept, knowledge_assertion,
                        document_intake, pipeline_job, pipeline_job_result TO rag_pipeline;
        INSERT INTO department (dept_code, default_name, layer_group, ad_group_name, is_active,
                                ojt_questions_json, pack_labels_json)
        VALUES ('OLD_DEPT', '폐지부서', 'common', 'grp_old', false, '["옛 질문"]'::jsonb, '{}'::jsonb)
        ON CONFLICT (dept_code) DO NOTHING;
        INSERT INTO document (doc_id, title, doc_type, knowledge_pack, dept_owner)
        VALUES ('PACK-BASE', '공통', 'official_policy', 'base', 'FIN'),
               ('PACK-BENCH', '벤치', 'official_policy', 'benchmark', 'FIN'),
               ('PACK-IT', 'IT 사규', 'official_policy', 'it_service', 'FIN'),
               ('PACK-ECO', '커머스 사규', 'official_policy', 'ecommerce', 'FIN')
        ON CONFLICT (doc_id) DO NOTHING;
    """)
    await owner.execute("""
        INSERT INTO user_account (user_id, login_id, name, dept_code, role, status)
        VALUES ($1, 'admin_set', '관리자', 'FIN', 'admin', 'active'),
               ($2, 'mgr_set', '재무팀장', 'FIN', 'dept_manager', 'active'),
               ($3, 'emp_set', '재무사원', 'FIN', 'employee', 'active'),
               ($4, 'chief_set', '대표이사', 'FIN', 'company_admin', 'active')
        ON CONFLICT (user_id) DO NOTHING
    """, ADMIN_ID, MGR_ID, EMP_ID, CHIEF_ID)


def _base_app_env(dsn: str, extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        "DATABASE_URL": dsn,
        "VECTOR_CHANNEL_ENABLED": "false",
        "EMBED_BASE_URL": "http://127.0.0.1:1/v1",
        "EMBED_TOKENIZER_PATH": tiny_tokenizer_path(),
        "EMBED_TOKENIZER_SHA256": tiny_tokenizer_sha256(),
        "LLM_BASE_URL": "",
        "SETTINGS_REFRESH_S": "0.1",
        "PIPE_SYNC_TIMEOUT_S": "0.5",
        "APP_PIPE_SYNC_ORIGIN": "",
        "APP_PIPE_SYNC_CA_FILE": "",
        "APP_PIPE_SYNC_TOKEN": "",
    }
    if extra:
        env.update(extra)
    return env


def _base_pipe_env(dsn: str, extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        "DATABASE_URL": dsn,
        "RAW_BUCKET": "isolated-fixture",
        "EMBED_TOKENIZER_PATH": tiny_tokenizer_path(),
        "EMBED_TOKENIZER_SHA256": tiny_tokenizer_sha256(),
        "SETTINGS_REFRESH_S": "0.1",
        "PIPE_SETTINGS_SYNC_TOKEN": SYNC_TOKEN,
    }
    if extra:
        env.update(extra)
    return env


def test_ojt_put_department_and_public_real_rag_app_and_worker_propagation(monkeypatch, caplog):
    secret_dept_q = "비밀키워드-부서질문-법인카드-정산"
    secret_pub_q = "비밀키워드-공개질문-온보딩-안내"

    async def run():
        async with isolated_db() as db:
            owner = db.owner
            await _seed_base(owner)
            for k, v in _base_app_env(db.dsn("rag_app")).items():
                monkeypatch.setenv(k, v)

            async def resolver(request):
                snap = request.app.state.settings_snapshot
                return _actor_ctx(request.headers.get("x-actor", "anonymous"), snap.active_pack)

            app1 = api_main.create_app(auth_resolver=resolver)
            app2 = api_main.create_app(auth_resolver=resolver)
            async with (
                app1.router.lifespan_context(app1),
                app2.router.lifespan_context(app2),
                http(app1) as c1,
                http(app2) as c2,
            ):
                # 1. 권한 · 소관 · 폐지 부서 검증
                assert (await c1.put(DEPT_OJT_URL.format(dept="FIN"), json={"questions": ["질문"]})).status_code == 401
                assert (
                    await c1.put(
                        DEPT_OJT_URL.format(dept="FIN"),
                        headers={"x-actor": "employee_fin"},
                        json={"questions": ["질문"]},
                    )
                ).status_code == 403
                # DEPT_MANAGER 타 부서 · 없는 부서 · 폐지 부서 → 404
                for bad_dept, actor in (
                    ("HR", "dept_manager_fin"),
                    ("GHOST", "admin"),
                    ("OLD_DEPT", "admin"),
                ):
                    r = await c1.put(
                        DEPT_OJT_URL.format(dept=bad_dept),
                        headers={"x-actor": actor},
                        json={"questions": ["질문"]},
                    )
                    assert r.status_code == 404 and r.json()["error"]["code"] == "NOT_FOUND"

                # 공개 OJT 수정: DEPT_MANAGER / EMPLOYEE → 403
                for actor in ("dept_manager_fin", "employee_fin"):
                    r = await c1.put(
                        PUBLIC_OJT_URL,
                        headers={"x-actor": actor},
                        json={"questions": ["질문1", "질문2", "질문3"]},
                    )
                    assert r.status_code == 403 and r.json()["error"]["code"] == "ROLE_REQUIRED"

                # 입력 검증 422 (NUL · 빈 항목 · 공백 전용 · 중복 제거 후 개수 미달)
                for bad_body in (
                    {"questions": ["정상", ""]},
                    {"questions": ["   "]},
                    {"questions": ["널\x00문자"]},
                ):
                    assert (
                        await c1.put(DEPT_OJT_URL.format(dept="FIN"), headers={"x-actor": "dept_manager_fin"}, json=bad_body)
                    ).status_code == 422
                assert (
                    await c1.put(
                        PUBLIC_OJT_URL,
                        headers={"x-actor": "admin"},
                        json={"questions": ["질문1", "질문1", "질문2"]},
                    )
                ).status_code == 422

                # 2. DEPT_MANAGER 자기 부서 수정 → 200, 중복 제거, 이벤트 로그 한 줄, 운영 로그 원문 미기록
                with caplog.at_level(logging.INFO):
                    r_dept = await c1.put(
                        DEPT_OJT_URL.format(dept="FIN"),
                        headers={"x-actor": "dept_manager_fin"},
                        json={"questions": [f"  {secret_dept_q}  ", "두 번째 재무 질문", secret_dept_q]},
                    )
                assert r_dept.status_code == 200, r_dept.text
                assert r_dept.headers["Cache-Control"] == "private, no-store"
                body = r_dept.json()
                assert body["audience"] == "department" and body["dept_code"] == "FIN"
                assert body["questions"] == [secret_dept_q, "두 번째 재무 질문"]
                assert body["trace_id"].startswith("adm-")

                # 3. ADMIN 공개 OJT 수정(3개) → 200, version +1
                with caplog.at_level(logging.INFO):
                    r_pub = await c1.put(
                        PUBLIC_OJT_URL,
                        headers={"x-actor": "admin"},
                        json={"questions": [secret_pub_q, "공개 질문 둘", "공개 질문 셋", secret_pub_q]},
                    )
                assert r_pub.status_code == 200, r_pub.text
                assert r_pub.headers["Cache-Control"] == "private, no-store"
                pub_body = r_pub.json()
                assert pub_body["audience"] == "public" and pub_body["dept_code"] is None
                assert pub_body["questions"] == [secret_pub_q, "공개 질문 둘", "공개 질문 셋"]
                assert await owner.fetchval("SELECT version FROM system_setting WHERE setting_key = 'public_ojt_questions'") == 2

                # 이벤트 로그 ojt_update 두 줄(같은 트랜잭션) + 운영 로그에 질문 원문 · 사용자 ID 없음(같은 일을 다시 쓰지 않음)
                rows = await owner.fetch(
                    "SELECT action, actor_user_id, detail_json::text AS d FROM auth_audit_log ORDER BY created_at, log_id")
                assert [(r["action"], r["actor_user_id"]) for r in rows] == [("ojt_update", MGR_ID), ("ojt_update", ADMIN_ID)]
                dept_detail, pub_detail = (json.loads(r["d"]) for r in rows)
                assert dept_detail == {"scope": "dept", "dept_code": "FIN", "before": dept_detail["before"],
                                       "after": [secret_dept_q, "두 번째 재무 질문"], "trace_id": body["trace_id"]}
                assert pub_detail == {"scope": "public", "before_version": 1, "after_version": 2,
                                      "before": pub_detail["before"], "after": pub_body["questions"], "trace_id": pub_body["trace_id"]}
                assert secret_dept_q not in caplog.text
                assert secret_pub_q not in caplog.text
                assert str(MGR_ID) not in caplog.text and str(ADMIN_ID) not in caplog.text
                events = {getattr(rec, "event", None) for rec in caplog.records}
                assert not {"ojt.department_updated", "ojt.public_updated"} & events

                # 4. app1 즉시 반영 + app2 폴링(0.1s) 수렴: OJT 보기 & QA suggested_questions 모두 반영
                r_view1 = await c1.get(OJT_VIEW_URL, headers={"x-actor": "employee_fin"})
                assert r_view1.json()["questions"] == [secret_dept_q, "두 번째 재무 질문"]

                await asyncio.sleep(0.35)
                r_view2 = await c2.get(OJT_VIEW_URL, headers={"x-actor": "employee_fin"})
                assert r_view2.json()["questions"] == [secret_dept_q, "두 번째 재무 질문"]
                r_pub2 = await c2.get(OJT_VIEW_URL, headers={"x-actor": "anonymous"})
                assert r_pub2.json()["questions"] == [secret_pub_q, "공개 질문 둘", "공개 질문 셋"]

                r_qa = await c2.post(
                    QA_URL,
                    headers={"x-actor": "employee_fin"},
                    json={"question": "존재하지 않는 규정에 대해 알려주세요"},
                )
                assert r_qa.status_code == 200 and r_qa.json()["result"] == "insufficient_evidence"
                assert r_qa.json()["suggested_questions"] == [secret_dept_q, "두 번째 재무 질문"]

                # 5. ADMIN 빈 목록(0개) 덮어쓰기 허용
                r_empty = await c1.put(DEPT_OJT_URL.format(dept="FIN"), headers={"x-actor": "admin"}, json={"questions": []})
                assert r_empty.status_code == 200 and r_empty.json()["questions"] == []

    asyncio.run(run())


def test_managed_ojt_questions_are_read_from_the_database(monkeypatch):
    """고칠 수 있는 추천 질문 조회: 역할 · 폐지 부서 · 주 부서 없음 · 저장 직후 · 공개 질문 행 없음. 감사는 남기지 않음."""
    async def run():
        async with isolated_db() as db:
            owner = db.owner
            await _seed_base(owner)
            for k, v in _base_app_env(db.dsn("rag_app"), {"SETTINGS_REFRESH_S": "3600"}).items():
                monkeypatch.setenv(k, v)

            async def resolver(request):
                return _actor_ctx(request.headers.get("x-actor", "anonymous"), request.app.state.settings_snapshot.active_pack)
            app = api_main.create_app(auth_resolver=resolver)
            async with app.router.lifespan_context(app), http(app) as client:
                async def read(actor):
                    return await client.get(MANAGED_OJT_URL, headers={"x-actor": actor})

                assert (await read("anonymous")).status_code == 401
                for actor, code in (("employee_fin", "ROLE_REQUIRED"), ("new_hire_fin", "ROLE_REQUIRED"), ("pending", "ACCOUNT_PENDING")):
                    refused = await read(actor)
                    put = await client.put(DEPT_OJT_URL.format(dept="FIN"), headers={"x-actor": actor}, json={"questions": []})
                    assert refused.status_code == put.status_code == 403
                    assert refused.json()["error"]["code"] == put.json()["error"]["code"] == code

                res = await read("admin")
                assert res.status_code == 200 and res.headers["Cache-Control"] == "private, no-store"
                body = res.json()
                active = await owner.fetch("SELECT dept_code, ojt_questions_json::text AS q FROM department WHERE is_active")
                expected = sorted((r["dept_code"], json.loads(r["q"])) for r in active)
                assert [(d["dept_code"], d["questions"]) for d in body["departments"]] == expected and len(expected) > 1
                assert "OLD_DEPT" not in [d["dept_code"] for d in body["departments"]]
                assert body["public"] == json.loads(await owner.fetchval(
                    "SELECT setting_value::text FROM system_setting WHERE setting_key = 'public_ojt_questions'"))
                assert body["trace_id"].startswith("adm-")

                mine = (await read("dept_manager_fin")).json()
                assert mine["public"] is None and mine["departments"] == [d for d in body["departments"] if d["dept_code"] == "FIN"]
                empty = (await read("dept_manager_old")).json()  # 주 부서가 폐지됨
                assert empty["public"] is None and empty["departments"] == []
                refused = await read("dept_manager_none")  # 주 부서가 없는 담당자는 수정과 같은 응답
                put = await client.put(DEPT_OJT_URL.format(dept="FIN"), headers={"x-actor": "dept_manager_none"}, json={"questions": []})
                assert refused.status_code == put.status_code == 503
                assert refused.json()["error"]["message"] == put.json()["error"]["message"]

                # 다른 서버가 방금 저장한 값: 이 앱의 스냅샷은 옛 값(갱신 간격 1시간)이지만 바로 보임
                await owner.execute("UPDATE department SET ojt_questions_json = '[\"방금 저장\"]'::jsonb WHERE dept_code = 'FIN'")
                await owner.execute("DELETE FROM system_setting WHERE setting_key = 'public_ojt_questions'")
                assert (await read("dept_manager_fin")).json()["departments"] == [{"dept_code": "FIN", "questions": ["방금 저장"]}]
                assert (await read("admin")).json()["public"] == []
                assert (await client.get(OJT_VIEW_URL, headers={"x-actor": "employee_fin"})).json()["questions"] != ["방금 저장"]
                assert await owner.fetchval("SELECT count(*) FROM auth_audit_log") == 0

    asyncio.run(run())


def test_pack_switch_gates_audit_rollback_concurrency_and_real_pipe_sync(monkeypatch, caplog):
    async def run():
        async with isolated_db() as db:
            owner = db.owner
            await _seed_base(owner)

            # 1. APP 먼저 기동(api_rate.policy 게시) → 실제 rag_pipeline 계정(department 2열 제한)으로 PIPE 2대 기동
            for k, v in _base_app_env(db.dsn("rag_app")).items():
                monkeypatch.setenv(k, v)

            async def resolver(request):
                snap = request.app.state.settings_snapshot
                return _actor_ctx(request.headers.get("x-actor", "admin"), snap.active_pack)

            app = api_main.create_app(auth_resolver=resolver)
            # 재인증 연동 뒤의 전환 동작(게이트 · 감사 · 동시성 · 동기화)을 보려고 재인증 차단만 관리자 확인으로 바꿈
            app.dependency_overrides[admin_settings.require_pack_switch_reauth] = deps.require_feature("manage_packs")
            async with app.router.lifespan_context(app), http(app) as client:
                for k, v in _base_pipe_env(db.dsn("rag_pipeline")).items():
                    monkeypatch.setenv(k, v)
                pipe_app = pipe_main.create_app()
                pipe_poller_app = pipe_main.create_app()

                from storage_fakes import MemoryOriginalStore
                with patch.object(pipe_main, "build_original_store", side_effect=lambda cfg, **_: MemoryOriginalStore(cfg.raw_bucket)):
                    async with contextlib.AsyncExitStack() as running:
                        # 부르는 PIPE 는 주기로 읽지 않음: 아래 stale 확인이 0.1초 주기와 겹치면 synced 가 됨
                        for pipe, every in ((pipe_app, "60"), (pipe_poller_app, "0.1")):
                            monkeypatch.setenv("SETTINGS_REFRESH_S", every)
                            await running.enter_async_context(pipe.router.lifespan_context(pipe))
                        # rag_pipeline 실제 권한 확인: 부서 업무 소개 조회는 거부(42501), 스냅샷은 정상 적재
                        assert await pipe_app.state.pool.fetchval("SELECT current_user") == "rag_pipeline"
                        with pytest.raises(Exception):
                            await pipe_app.state.pool.fetch("SELECT mission_profile FROM department")
                        assert pipe_app.state.settings_snapshot.active_pack == "it_service"
                        assert pipe_app.state.settings_snapshot.departments["FIN"] is True

                        # 2. 실제 PIPE ASGI 앱으로 내부 HTTPS 클라이언트 연결
                        pipe_http = httpx.AsyncClient(
                            base_url="https://pipe.internal",
                            transport=httpx.ASGITransport(app=pipe_app),
                        )
                        pipe_sync = PipeSyncClient(pipe_http, token=SYNC_TOKEN, timeout_s=1.0)
                        app.state.pipe_sync_client = pipe_sync
                        try:
                            # 초기 GET /admin/v1/packs → synced
                            r_init = await client.get(PACKS_URL)
                            assert r_init.status_code == 200
                            assert r_init.json()["active_pack"] == "it_service"
                            assert r_init.json()["status"] == "synced"
                            assert r_init.json()["sync_details"] == {"app": "synced", "pipe": "synced"}

                            # 유효하지 않은 팩 · base · benchmark → 422
                            for bad_pack in ("base", "benchmark", "nonexistent_pack"):
                                r_bad = await client.put(PACK_ACTIVE_URL, json={"active_pack": bad_pack})
                                assert r_bad.status_code == 422 and r_bad.json()["error"]["code"] == "VALIDATION_FAILED"

                            # 무변경(현재 it_service → it_service) → 200, 감사 0건, warnings=[]
                            r_noop = await client.put(PACK_ACTIVE_URL, json={"active_pack": "it_service"})
                            assert r_noop.status_code == 200
                            assert r_noop.json()["warnings"] == []
                            assert r_noop.json()["status"] == "synced"
                            assert await owner.fetchval("SELECT count(*) FROM auth_audit_log WHERE action = 'pack_switch'") == 0

                            # 게이트 1: 평가 없음 → 사유 없으면 409
                            r_no_eval = await client.put(PACK_ACTIVE_URL, json={"active_pack": "ecommerce"})
                            assert r_no_eval.status_code == 409 and r_no_eval.json()["error"]["detail"]["reason"] == "NO_RECENT_EVAL"

                            # 게이트 2: 강제 전환 사유에 치명 PII(주민번호) → 400 VALIDATION_FAILED, DB 미변경
                            r_pii_block = await client.put(
                                PACK_ACTIVE_URL,
                                json={"active_pack": "ecommerce", "reason": "담당자 900101-1234567 확인 완료"},
                            )
                            assert r_pii_block.status_code == 400
                            assert r_pii_block.json()["error"]["code"] == "VALIDATION_FAILED"
                            assert app.state.settings_snapshot.active_pack == "it_service"

                            # 게이트 3: enforce=false + 연락처 PII 포함 사유 → 강제 전환 200 + 마스킹 + WARN:PII_IN_REASON + PIPE 즉시 reload
                            r_forced = await client.put(
                                PACK_ACTIVE_URL,
                                json={"active_pack": "ecommerce", "reason": "파일럿 전환 승인 010-1234-5678"},
                            )
                            assert r_forced.status_code == 200, r_forced.text
                            fb = r_forced.json()
                            assert fb["active_pack"] == "ecommerce"
                            assert fb["status"] == "synced"
                            assert fb["sync_details"] == {"app": "synced", "pipe": "synced"}
                            assert fb["warnings"] == ["WARN:PII_IN_REASON"]
                            assert pipe_app.state.settings_snapshot.active_pack == "ecommerce"
                            assert pipe_app.state.settings_snapshot.active_packs_version == 2

                            # 감사 로그 detail_json 확인(마스킹 · forced=true · before/after · gate · trace_id)
                            audit_row = await owner.fetchrow(
                                "SELECT actor_user_id, detail_json::text AS detail"
                                " FROM auth_audit_log WHERE action = 'pack_switch' ORDER BY created_at DESC LIMIT 1"
                            )
                            assert audit_row["actor_user_id"] == ADMIN_ID
                            detail = json.loads(audit_row["detail"])
                            assert detail["before"] == "it_service" and detail["after"] == "ecommerce"
                            assert detail["forced"] is True
                            assert "010-1234-5678" not in detail["reason"]
                            assert detail["gate"]["reason"] == "NO_RECENT_EVAL"
                            assert detail["trace_id"] == fb["trace_id"]

                            # 2번째 PIPE 인스턴스도 0.1s 폴링으로 자동 수렴
                            await asyncio.sleep(0.35)
                            assert pipe_poller_app.state.settings_snapshot.active_pack == "ecommerce"
                            assert pipe_poller_app.state.settings_snapshot.active_packs_version == 2

                            # 게이트 4: 15일 전 평가(DB NOW() 기준 만료) → 409
                            await owner.execute("""
                                INSERT INTO pack_eval_run (knowledge_pack, eval_scope, recall_at_5, citation_precision,
                                                           acl_leak_count, law_mix_count, passed, evaluated_at)
                                VALUES ('it_service', 'full', 0.95, 0.96, 0, 0, true, NOW() - interval '15 days')
                            """)
                            assert (await client.put(PACK_ACTIVE_URL, json={"active_pack": "it_service"})).status_code == 409

                            # 게이트 5: eval_scope='qa' (recall_at_5 NULL) → 409
                            await owner.execute("""
                                INSERT INTO pack_eval_run (knowledge_pack, eval_scope, recall_at_5, citation_precision,
                                                           acl_leak_count, law_mix_count, passed, evaluated_at)
                                VALUES ('it_service', 'qa', NULL, 0.98, 0, 0, true, NOW())
                            """)
                            r_qa = await client.put(PACK_ACTIVE_URL, json={"active_pack": "it_service"})
                            assert r_qa.status_code == 409 and r_qa.json()["error"]["detail"]["reason"] == "INCOMPLETE_METRICS"

                            # 게이트 6: 보안 위반(acl_leak_count=1 또는 law_mix_count=1) → 사유가 있어도 409 절대 차단!
                            await owner.execute("""
                                INSERT INTO pack_eval_run (knowledge_pack, eval_scope, recall_at_5, citation_precision,
                                                           acl_leak_count, law_mix_count, passed, evaluated_at)
                                VALUES ('it_service', 'full', 0.99, 0.99, 1, 0, false, NOW() + interval '1 second')
                            """)
                            r_sec = await client.put(
                                PACK_ACTIVE_URL,
                                json={"active_pack": "it_service", "reason": "긴급 강제 전환 사유"},
                            )
                            assert r_sec.status_code == 409 and r_sec.json()["error"]["detail"]["reason"] == "SECURITY_VIOLATION"

                            # 게이트 7: 뒤에 온 검색 평가가 깨끗해도 full 평가의 보안 위반은 그대로 막고(26차 3-2),
                            # evaluation_days 를 줄여 기간 밖이 되더라도 acl_leak_count · law_mix_count 모두 차단하며
                            # 같은 eval_scope(full)를 깨끗하게 다시 돌릴 때만 풀림
                            async def save_gate(version, value):
                                r = await client.put("/admin/v1/settings/policies/pack_gate", json={"version": version, "value": value, "reason": "기준 변경"})
                                assert r.status_code == 200, r.text

                            add_eval = """
                                INSERT INTO pack_eval_run (knowledge_pack, eval_scope, recall_at_5, citation_precision,
                                                           acl_leak_count, law_mix_count, passed, evaluated_at)
                                VALUES ('it_service', $1, 0.88, $2, 0, 0, true, NOW() + make_interval(secs => $3))
                            """
                            await owner.execute(add_eval, "retrieval", None, 2)
                            r_still = await client.put(PACK_ACTIVE_URL, json={"active_pack": "it_service", "reason": "긴급 강제 전환 사유"})
                            assert r_still.status_code == 409 and r_still.json()["error"]["detail"]["reason"] == "SECURITY_VIOLATION"

                            await save_gate(0, {"recall_at_5": 0.85, "citation_precision": 0.9, "evaluation_days": 1})
                            with patch.object(pipe_sync, "sync", wraps=pipe_sync.sync) as sync_spy:
                                for idx, (acl_leak, law_mix) in enumerate(((1, 0), (0, 1))):
                                    await owner.execute("DELETE FROM pack_eval_run WHERE knowledge_pack = 'it_service'")
                                    await owner.execute(
                                        """
                                        INSERT INTO pack_eval_run (knowledge_pack, eval_scope, recall_at_5, citation_precision,
                                                                   acl_leak_count, law_mix_count, passed, evaluated_at)
                                        VALUES ('it_service', 'full', 0.99, 0.99, $1, $2, false, NOW() - interval '2 days')
                                        """,
                                        acl_leak,
                                        law_mix,
                                    )
                                    await owner.execute("""
                                        INSERT INTO pack_eval_run (knowledge_pack, eval_scope, recall_at_5, citation_precision,
                                                                   acl_leak_count, law_mix_count, passed, evaluated_at)
                                        VALUES ('it_service', 'retrieval', 0.99, NULL, 0, 0, true, NOW() - interval '1 hour')
                                    """)
                                    calls_before = sync_spy.call_count
                                    r_win = await client.put(
                                        PACK_ACTIVE_URL,
                                        json={"active_pack": "it_service", "reason": "기간 축소 뒤 강제 전환 시도"},
                                    )
                                    assert r_win.status_code == 409 and r_win.json()["error"]["detail"]["reason"] == "SECURITY_VIOLATION"
                                    assert json.loads(await owner.fetchval(
                                        "SELECT setting_value::text FROM system_setting WHERE setting_key = 'active_packs'"
                                    ))["active_pack"] == "ecommerce"
                                    assert app.state.settings_snapshot.active_pack == "ecommerce"
                                    assert sync_spy.call_count == calls_before

                                    await owner.execute(add_eval, "full", 0.95, 3 + idx)
                                    r_ret = await client.put(PACK_ACTIVE_URL, json={"active_pack": "it_service"})
                                    assert r_ret.status_code == 200 and r_ret.json()["active_pack"] == "it_service"
                                    assert r_ret.json()["status"] == "synced"
                                    assert sync_spy.call_count == calls_before + 1
                                    if idx == 0:
                                        r_back = await client.put(
                                            PACK_ACTIVE_URL,
                                            json={"active_pack": "ecommerce", "reason": "법령 혼입 검증 전 복귀"},
                                        )
                                        assert r_back.status_code == 200 and r_back.json()["active_pack"] == "ecommerce"
                            latest_detail = json.loads(await owner.fetchval(
                                "SELECT detail_json::text FROM auth_audit_log WHERE action = 'pack_switch' ORDER BY created_at DESC LIMIT 1"
                            ))
                            assert latest_detail["forced"] is False and latest_detail["gate"]["passed"] is True
                            gate_at = latest_detail["gate"]["evaluated_at"]
                            assert gate_at.endswith("+09:00") and datetime.fromisoformat(gate_at) == await owner.fetchval(
                                "SELECT evaluated_at FROM pack_eval_run WHERE eval_id = $1", UUID(latest_detail["gate"]["eval_id"])
                            )

                            # 게이트 8: pack_gate_mode.enforce = true → 미달/없음 시 사유가 있어도 409 차단
                            async def save_mode(actor, version, enforce):
                                return await client.put("/admin/v1/settings/policies/pack_gate_mode", headers={"x-actor": actor},
                                                        json={"version": version, "value": {"enforce": enforce}, "reason": "자동 차단 승인"})
                            assert (await save_mode("dept_manager_fin", 1, True)).status_code == 403
                            assert (await save_mode("admin", 1, True)).json()["version"] == 2
                            saved = json.loads(await owner.fetchval("SELECT detail_json FROM auth_audit_log WHERE action = 'policy_update' AND detail_json ->> 'key' = 'pack_gate_mode'"))
                            assert (saved["before"], saved["after"], saved["reason"]) == ({"enforce": False}, {"enforce": True}, "자동 차단 승인")
                            r_enf = await client.put(
                                PACK_ACTIVE_URL,
                                json={"active_pack": "ecommerce", "reason": "사유 제출"},
                            )
                            assert r_enf.status_code == 409

                            # 정상 full 통과 행 추가 → enforce=true 에서도 정상 전환 200
                            await owner.execute("""
                                INSERT INTO pack_eval_run (knowledge_pack, eval_scope, recall_at_5, citation_precision,
                                                           acl_leak_count, law_mix_count, passed, evaluated_at)
                                VALUES ('ecommerce', 'full', 0.90, 0.95, 0, 0, true, NOW() + interval '3 seconds')
                            """)

                            # 회사가 기준을 바꾸면 다음 전환부터: 0.95 로 올리면 막히고 0.5 로 낮추면 지나감
                            await save_gate(1, {"recall_at_5": 0.95, "citation_precision": 0.9, "evaluation_days": 14})
                            r_strict = await client.put(PACK_ACTIVE_URL, json={"active_pack": "ecommerce"})
                            assert r_strict.status_code == 409 and r_strict.json()["error"]["detail"]["reason"] == "QUALITY_BELOW_THRESHOLD"
                            loose = {"recall_at_5": 0.5, "citation_precision": 0.5, "evaluation_days": 30}
                            await save_gate(2, loose)

                            # 감사 실패 시 활성 팩 롤백 검증
                            ver_before = await owner.fetchval(
                                "SELECT version FROM system_setting WHERE setting_key = 'active_packs'"
                            )
                            with patch.object(audit, "record", side_effect=RuntimeError("audit write boom")):
                                async with httpx.AsyncClient(
                                    transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
                                    base_url="http://test",
                                ) as no_raise_client:
                                    r_fail = await no_raise_client.put(PACK_ACTIVE_URL, json={"active_pack": "ecommerce"})
                            assert r_fail.status_code == 500
                            assert r_fail.json()["error"]["code"] == "INTERNAL_ERROR"
                            assert await owner.fetchval(
                                "SELECT version FROM system_setting WHERE setting_key = 'active_packs'"
                            ) == ver_before
                            assert app.state.settings_snapshot.active_pack == "it_service"

                            # 동시 전환 FOR UPDATE 직렬화 검증 (같은 대상으로 2개 동시 요청 → 1건 전환 + 1건 무변경, 감사 정확히 +1)
                            audit_before = await owner.fetchval(
                                "SELECT count(*) FROM auth_audit_log WHERE action = 'pack_switch'"
                            )
                            res_a, res_b = await asyncio.gather(
                                client.put(PACK_ACTIVE_URL, json={"active_pack": "ecommerce"}),
                                client.put(PACK_ACTIVE_URL, json={"active_pack": "ecommerce"}),
                            )
                            assert res_a.status_code == 200 and res_b.status_code == 200
                            assert await owner.fetchval(
                                "SELECT count(*) FROM auth_audit_log WHERE action = 'pack_switch'"
                            ) == audit_before + 1
                            assert json.loads(await owner.fetchval(
                                "SELECT detail_json::text FROM auth_audit_log WHERE action = 'pack_switch' ORDER BY created_at DESC LIMIT 1"
                            ))["gate"]["criteria"] == loose  # 기준을 낮춰 지나간 전환이 구별됨
                            assert await owner.fetchval(
                                "SELECT version FROM system_setting WHERE setting_key = 'active_packs'"
                            ) == ver_before + 1

                            # PIPE 미응답 / stale 상태 → partial_sync 반환 + DB 비롤백
                            class StaleClient:
                                async def sync(self, op, target_version, policy_key=None):
                                    return "stale"

                            class DownClient:
                                async def sync(self, op, target_version, policy_key=None):
                                    return "unreachable"

                            app.state.pipe_sync_client = DownClient()
                            r_down = await client.put(PACK_ACTIVE_URL, json={"active_pack": "it_service"})
                            assert r_down.status_code == 200
                            assert r_down.json()["active_pack"] == "it_service"
                            assert r_down.json()["status"] == "partial_sync"
                            assert r_down.json()["sync_details"] == {"app": "synced", "pipe": "unreachable"}
                            # DB 는 롤백되지 않음
                            assert json.loads(await owner.fetchval(
                                "SELECT setting_value::text FROM system_setting WHERE setting_key = 'active_packs'"
                            ))["active_pack"] == "it_service"

                            app.state.pipe_sync_client = StaleClient()
                            r_stale = await client.get(PACKS_URL)
                            assert r_stale.status_code == 200
                            assert r_stale.json()["status"] == "partial_sync"
                            assert r_stale.json()["sync_details"] == {"app": "synced", "pipe": "stale"}

                            # GET /admin/v1/packs 는 로컬 스냅샷이 뒤처져 있어도 DB 정본을 읽어 맞추고 probe 수행
                            await owner.execute("""
                                UPDATE system_setting
                                SET setting_value = '{"active_pack": "ecommerce", "active_packs": ["base", "ecommerce"]}'::jsonb,
                                    version = version + 1
                                WHERE setting_key = 'active_packs'
                            """)
                            app.state.pipe_sync_client = pipe_sync
                            # 아직 PIPE 가 reload 전이면 probe 결과 stale, APP 은 DB 정본 ecommerce 로 즉시 갱신
                            r_db_auth = await client.get(PACKS_URL)
                            assert r_db_auth.status_code == 200
                            assert r_db_auth.json()["active_pack"] == "ecommerce"
                            assert app.state.settings_snapshot.active_pack == "ecommerce"
                            assert r_db_auth.json()["sync_details"]["pipe"] == "stale"
                        finally:
                            await pipe_http.aclose()

    asyncio.run(run())


def test_pack_switch_direct_put_blocked_until_reauth(monkeypatch):
    """재인증 증명 없이: 유효한 ADMIN 세션이 게이트를 통과한 다른 팩으로 APP 을 직접 불러도 403 REAUTH_REQUIRED, 아무것도 안 바뀜."""

    async def run():
        async with isolated_db() as db:
            owner = db.owner
            await _seed_base(owner)
            await owner.execute("""
                INSERT INTO pack_eval_run (knowledge_pack, eval_scope, recall_at_5, citation_precision,
                                           acl_leak_count, law_mix_count, passed, evaluated_at)
                VALUES ('ecommerce', 'full', 0.95, 0.96, 0, 0, true, NOW())
            """)
            for k, v in _base_app_env(db.dsn("rag_app")).items():
                monkeypatch.setenv(k, v)

            async def resolver(request):
                snap = request.app.state.settings_snapshot
                return _actor_ctx(request.headers.get("x-actor", "admin"), snap.active_pack)

            app = api_main.create_app(auth_resolver=resolver)
            async with app.router.lifespan_context(app), http(app) as client:
                for k, v in _base_pipe_env(db.dsn("rag_pipeline")).items():
                    monkeypatch.setenv(k, v)
                pipe_app = pipe_main.create_app()
                from storage_fakes import MemoryOriginalStore
                with (
                    patch.object(pipe_main, "build_original_store", side_effect=lambda cfg, **_: MemoryOriginalStore(cfg.raw_bucket)),
                    patch.object(internal_sync, "reload_pipe_snapshot", wraps=internal_sync.reload_pipe_snapshot) as reload,
                ):
                    async with pipe_app.router.lifespan_context(pipe_app), httpx.AsyncClient(
                        base_url="https://pipe.internal", transport=httpx.ASGITransport(app=pipe_app),
                    ) as pipe_http:
                        app.state.pipe_sync_client = PipeSyncClient(pipe_http, token=SYNC_TOKEN, timeout_s=1.0)

                        async def state():
                            row = await owner.fetchrow(
                                "SELECT setting_value::text AS value, version FROM system_setting"
                                " WHERE setting_key = 'active_packs'"
                            )
                            snaps = (app.state.settings_snapshot, pipe_app.state.settings_snapshot)
                            return (row["value"], row["version"], await owner.fetchval("SELECT count(*) FROM auth_audit_log"),
                                    [(s.active_pack, s.active_packs_version) for s in snaps], reload.call_count)

                        before = await state()
                        assert before[3] == [("it_service", 1), ("it_service", 1)]
                        # 게이트 통과 팩 · 사유 있음 · 본문 검증에 걸릴 팩 모두 본문을 보기 전에 같은 403
                        for body in ({"active_pack": "ecommerce"}, {"active_pack": "ecommerce", "reason": "전환 승인"},
                                     {"active_pack": "base"}):
                            r = await client.put(PACK_ACTIVE_URL, json=body)
                            assert r.status_code == 403, r.text
                            assert r.json()["error"]["code"] == "REAUTH_REQUIRED"
                            assert r.json()["error"]["message"] == "관리자 비밀번호를 다시 확인해 주세요."
                        assert await state() == before

                        # 비관리자는 관리자 확인에서 먼저 ROLE_REQUIRED(기존 그대로)
                        r_mgr = await client.put(PACK_ACTIVE_URL, json={"active_pack": "ecommerce"},
                                                 headers={"x-actor": "dept_manager_fin"})
                        assert r_mgr.status_code == 403 and r_mgr.json()["error"]["code"] == "ROLE_REQUIRED"

                        # 조회는 그대로 200
                        r_get = await client.get(PACKS_URL)
                        assert r_get.status_code == 200 and r_get.json()["active_pack"] == "it_service"
                        assert await state() == before

    asyncio.run(run())


def test_startup_lifecycle_pinning_deprecated_env_missing_key_and_llm_egress(monkeypatch, tmp_path, caplog):
    policy_path = tmp_path / "llm-policy.json"
    policy_path.write_text(json.dumps({
        "rules": [{
            "provider": "openai",
            "origin": "https://api.openai.com",
            "purposes": ["qa"],
            "packs": ["it_service"],
            "grades": ["D"],
            "fields": ["question", "titles", "departments", "evidence"],
        }]
    }))

    async def run():
        async with isolated_db() as db:
            owner = db.owner
            await _seed_base(owner)
            await owner.execute("""
                UPDATE system_setting
                SET setting_value = '{"active_pack": "ecommerce", "active_packs": ["base", "ecommerce"]}'::jsonb
                WHERE setting_key = 'active_packs';
                INSERT INTO pack_eval_run (knowledge_pack, eval_scope, recall_at_5, citation_precision,
                                           acl_leak_count, law_mix_count, passed, evaluated_at)
                VALUES ('it_service', 'full', 0.90, 0.95, 0, 0, true, NOW()),
                       ('ecommerce', 'full', 0.90, 0.95, 0, 0, true, NOW());
            """)

            # 1. 재시작 뒤 DB 활성 팩 유지 + 구 ACTIVE_PACKS 무시 및 경고 로그 1회
            env = _base_app_env(db.dsn("rag_app"), {
                "ACTIVE_PACKS": "base,it_service",
                "LLM_PROVIDER": "openai",
                "LLM_MODEL": "gpt-5.1",
                "LLM_API_KEY": "synthetic-key",
                "LLM_TRANSFER_POLICY_FILE": str(policy_path),
            })
            for k, v in env.items():
                monkeypatch.setenv(k, v)

            switch_during_request = False

            async def resolver(request):
                # 요청 진입 시점의 스냅샷을 고정한 뒤 도중에 app.state 스냅샷을 바꿔치기해 503 레이스 부재를 검증
                from rag_shared.auth_context import pinned_active_pack

                pack = pinned_active_pack(request)
                if switch_during_request:
                    other = "it_service" if pack == "ecommerce" else "ecommerce"
                    request.app.state.settings_snapshot = SimpleNamespace(
                        **{**request.app.state.settings_snapshot.__dict__, "active_pack": other}
                    )
                return _actor_ctx(request.headers.get("x-actor", "admin"), pack)

            with caplog.at_level(logging.WARNING):
                app = api_main.create_app(auth_resolver=resolver)
                app.dependency_overrides[admin_settings.require_pack_switch_reauth] = deps.require_feature("manage_packs")  # 전환 뒤 경고를 보려고
                async with app.router.lifespan_context(app), http(app) as client:
                    # DB 정본 ecommerce 유지 (ACTIVE_PACKS=base,it_service 무시됨)
                    assert app.state.settings_snapshot.active_pack == "ecommerce"
                    deprecated = [r for r in caplog.records if getattr(r, "event", None) == "startup.deprecated_env"]
                    assert len(deprecated) == 1
                    # 기동 시 ecommerce 는 정책에 없으므로 startup.llm_egress 경고 1회 발생
                    egress_before = len([r for r in caplog.records if getattr(r, "event", None) == "startup.llm_egress"])
                    assert egress_before == 1

                    # it_service(정책 허용) → ecommerce(정책 미허용) 전환 시 원격 LLM 전송 정책 재점검 경고 재발생
                    assert (await client.put(PACK_ACTIVE_URL, json={"active_pack": "it_service"})).status_code == 200
                    assert (await client.put(PACK_ACTIVE_URL, json={"active_pack": "ecommerce"})).status_code == 200
                    egress_after = len([r for r in caplog.records if getattr(r, "event", None) == "startup.llm_egress"])
                    assert egress_after == 2

                    # 요청 도중 스냅샷이 바뀌어도 _check_feedback_pack 이 요청 고정 스냅샷을 써서 503 이 나지 않음
                    switch_during_request = True
                    r_fb = await client.post(
                        FEEDBACK_URL,
                        headers={"x-actor": "employee_fin"},
                        json={
                            "feedback_type": "error_report",
                            "question": "법인카드 정산 기한은?",
                            "answer": "매월 말일까지 정산합니다.",
                            "cited_chunk_ids": [],
                        },
                    )
                    assert r_fb.status_code == 201, r_fb.text

            # 2. system_setting('active_packs') 누락 시 기동 실패(조용한 폴백 금지)
            await owner.execute("DELETE FROM system_setting WHERE setting_key = 'active_packs'")
            monkeypatch.delenv("ACTIVE_PACKS", raising=False)
            app_missing = api_main.create_app()
            with pytest.raises(RuntimeError, match="active_packs"):
                async with app_missing.router.lifespan_context(app_missing):
                    pass

    asyncio.run(run())


async def _install_local_auth(owner) -> None:
    """로그인 모듈의 표와 권한(보안 담당의 SQL 그대로)."""
    infra = Path(__file__).resolve().parents[2] / "infra"
    async with owner.transaction():
        await owner.execute("""
            DO $$ BEGIN
                IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='rag_auth') THEN
                    CREATE ROLE rag_auth LOGIN;
                END IF;
                IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='rag_db_migrator') THEN
                    CREATE ROLE rag_db_migrator NOLOGIN NOINHERIT;
                END IF;
            END $$;
        """)
        if not await owner.fetchval("SELECT to_regclass('upmutok_auth.session') IS NOT NULL"):
            await owner.execute((infra / "rehearsal/fixtures/prepare-local-auth.sql").read_text())
            await owner.execute("""
                GRANT USAGE ON SCHEMA upmutok_auth TO rag_auth,rag_batch;
                GRANT SELECT (user_id,login_id,password_hash,status,auth_provider,name,dept_code,extra_depts,role,access_end_date)
                    ON public.user_account TO rag_auth;
                SET LOCAL ROLE rag_db_migrator;
                SET LOCAL search_path = pg_catalog, pg_temp;
            """)
            await owner.execute((infra / "database/proposals/local-auth/local-auth.sql").read_text())
        else:
            await owner.execute("""
                GRANT USAGE ON SCHEMA upmutok_auth TO rag_auth,rag_batch;
                GRANT SELECT (user_id,login_id,password_hash,status,auth_provider,name,dept_code,extra_depts,role,access_end_date)
                    ON public.user_account TO rag_auth;
            """)


def _local_auth_env(db) -> dict[str, str]:
    return _base_app_env(db.dsn("rag_app"), {
        "AUTH_MODE": "local", "AUTH_REQUIRED": "true", "AUTH_PUBLIC_ORIGIN": WEB_ORIGIN,
        "AUTH_DATABASE_URL": db.dsn("rag_auth"), "AUTH_HMAC_KEY": secrets.token_urlsafe(36),
        "AUTH_LOCK_MAX_FAILURES": "5",
    })


async def _set_password(owner, user_id: UUID, secret: str) -> None:
    await owner.execute("""
        UPDATE user_account SET auth_provider='local',password_hash=public.crypt($1,public.gen_salt('bf',6))
        WHERE user_id=$2
    """, secret, user_id)


def test_local_pack_reauthentication_and_audit(monkeypatch, caplog):
    """Use the real LOCAL resolver and roles, with no dependency overrides."""
    from rag_api.auth.login import COOKIE
    from rag_shared.errors import ApiError

    async def run():
        async with isolated_db() as db:
            owner = db.owner
            await _seed_base(owner)
            await _install_local_auth(owner)
            secret = secrets.token_urlsafe(24)
            await _set_password(owner, ADMIN_ID, secret)
            for k, v in _local_auth_env(db).items():
                monkeypatch.setenv(k, v)
            caplog.set_level(logging.INFO, logger="rag_api.auth.pack_reauth")
            app = api_main.create_app()
            async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url=WEB_ORIGIN, headers={"Origin": WEB_ORIGIN}
            ) as client:
                login = "/api/v1/auth/login"
                route = PACKS_URL + "/reauth"
                change = {"active_pack": "ecommerce", "reason": "검증용 전환"}
                service = app.state.login_service

                async def signin(password):
                    return await client.post(login, json={"identifier": "admin_set", "password": password})

                async def recheck(password):
                    return await client.post(route, json={"password": password, "change": change})

                async def reject(session):
                    with pytest.raises(ApiError) as exc:
                        await service.reauthenticate(ADMIN_ID, session, secret, "127.0.0.1")
                    assert exc.value.http_status == 403 and exc.value.code == "REAUTH_REQUIRED"

                assert (await signin(secret)).status_code == 200
                session = client.cookies[COOKIE]
                verified = await recheck(secret)
                assert verified.status_code == 200
                ticket = verified.json()["grant"]
                results = await asyncio.gather(*(
                    client.put(PACK_ACTIVE_URL, json=change, headers={"X-Pack-Reauth": ticket}) for _ in range(4)
                ))
                assert sorted(r.status_code for r in results) == [200, 403, 403, 403]
                assert next(r for r in results if r.status_code == 200).json()["active_pack"] == "ecommerce"
                assert await owner.fetchval("SELECT count(*) FROM auth_audit_log WHERE action='login'") == 1
                records = await owner.fetch("""
                    SELECT actor_user_id, detail_json::text AS detail FROM auth_audit_log WHERE action='pack_switch'
                """)
                assert len(records) == 1 and records[0]["actor_user_id"] == ADMIN_ID
                assert json.loads(records[0]["detail"])["reauthenticated"] is True
                assert client.cookies[COOKIE] == session
                assert (await client.post("/api/v1/auth/logout")).status_code == 204
                await reject(session)
                assert (await signin(secret)).status_code == 200
                current = client.cookies[COOKIE]
                await reject(session)  # 살아 있는 세션이 있어도 옛 토큰으로는 안 됨
                await owner.execute("""
                    UPDATE upmutok_auth.session SET created_at=now()-interval '2 hours',
                        last_seen=now()-interval '1 hour',expires_at=now()-interval '1 second'
                    WHERE user_id=$1 AND revoked_at IS NULL
                """, ADMIN_ID)
                await reject(current)
                assert (await signin(secret)).status_code == 200
                current = client.cookies[COOKIE]
                await owner.execute("UPDATE user_account SET role='employee' WHERE user_id=$1", ADMIN_ID)
                await service.reauthenticate(ADMIN_ID, current, secret, "127.0.0.1")  # 본인 확인만. 권한은 라우트가 봄
                assert _refusal(await recheck(secret)) == (403, "ROLE_REQUIRED")
                assert _refusal(await client.put(PACK_ACTIVE_URL, json=change, headers={"X-Pack-Reauth": ticket})) == (403, "ROLE_REQUIRED")
                await owner.execute("UPDATE user_account SET role='admin',status='inactive' WHERE user_id=$1", ADMIN_ID)
                await reject(current)
                assert (await recheck(secret)).status_code == 401
                await owner.execute("UPDATE user_account SET status='active' WHERE user_id=$1", ADMIN_ID)
                await reject(current)
                assert (await signin(secret)).status_code == 200
                bad = secrets.token_urlsafe(24)
                for request in (signin, recheck, signin, recheck):
                    assert (await request(bad)).status_code == 401
                assert (await recheck(bad)).status_code == 429
                assert (await signin(secret)).status_code == 429
                assert (await recheck(secret)).status_code == 429
                assert await owner.fetchval("SELECT count(*) FROM upmutok_auth.login_failure") == 5
                assert await owner.fetchval("SELECT count(*) FROM auth_audit_log WHERE action='pack_switch'") == 1
                codes = [r.code for r in caplog.records if getattr(r, "event", "") == "pack.reauth"]
                assert codes == ["VERIFIED", "INVALID_CREDENTIALS", "INVALID_CREDENTIALS",
                                 "AUTH_THROTTLED", "AUTH_THROTTLED"]
                assert not any(s in caplog.text + records[0]["detail"] for s in (bad, secret, ticket, session))

    asyncio.run(run())


@contextlib.asynccontextmanager
async def _signed_in(monkeypatch, role: str):
    """합성 LOCAL 계정으로 실제 로그인한 브라우저. 인증 의존성을 바꿔 끼우지 않음."""
    async with isolated_db() as db:
        owner, secret = db.owner, secrets.token_urlsafe(24)
        await _seed_base(owner)
        await _install_local_auth(owner)
        await owner.execute("UPDATE user_account SET role=$1 WHERE user_id=$2", role, EMP_ID)
        await _set_password(owner, EMP_ID, secret)
        for k, v in _local_auth_env(db).items():
            monkeypatch.setenv(k, v)
        app = api_main.create_app()
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=WEB_ORIGIN, headers={"Origin": WEB_ORIGIN}
        ) as client:
            r = await client.post("/api/v1/auth/login", json={"identifier": "emp_set", "password": secret})
            assert r.status_code == 200, r.text

            async def reauth(change):
                return await client.post(PACKS_URL + "/reauth", json={"password": secret, "change": change})

            async def switch(change, grant):
                return await client.put(PACK_ACTIVE_URL, json=change, headers={"X-Pack-Reauth": grant})

            async def state():
                return (await owner.fetchval("SELECT version FROM system_setting WHERE setting_key='active_packs'"),
                        await owner.fetchval("SELECT count(*) FROM auth_audit_log WHERE action='pack_switch'"))

            yield SimpleNamespace(owner=owner, app=app, secret=secret, client=client, reauth=reauth, switch=switch, state=state)


def _refusal(response) -> tuple[int, str]:
    return response.status_code, response.json()["error"]["code"]


TO_ECOMMERCE = {"active_pack": "ecommerce", "reason": "검증용 전환"}
TO_IT = {"active_pack": "it_service", "reason": "검증용 전환"}


@pytest.mark.parametrize("role", ["company_admin", "admin"])
def test_pack_switch_from_reauth_to_put(monkeypatch, role):
    """재인증 POST 부터 전환 PUT 까지: 전사 관리자와 시스템 관리자는 허가 하나로 한 번만 바꾸고, 그 사이 권한이나 세션을 거두면 막힘."""
    async def run():
        async with _signed_in(monkeypatch, role) as me:
            before = await me.state()
            assert (await me.client.get(PACKS_URL)).status_code == 200
            issued = await me.reauth(TO_ECOMMERCE)
            assert issued.status_code == 200, issued.text
            done = await me.switch(TO_ECOMMERCE, issued.json()["grant"])
            assert (done.status_code, done.json().get("active_pack")) == (200, "ecommerce"), done.text
            assert _refusal(await me.switch(TO_ECOMMERCE, issued.json()["grant"])) == (403, "REAUTH_REQUIRED")
            after = await me.state()
            assert after == (before[0] + 1, before[1] + 1)

            unused = (await me.reauth(TO_IT)).json()["grant"]
            await me.owner.execute("UPDATE user_account SET role='employee' WHERE user_id=$1", EMP_ID)
            assert _refusal(await me.switch(TO_IT, unused)) == (403, "ROLE_REQUIRED")
            await me.owner.execute("UPDATE user_account SET role=$1 WHERE user_id=$2", role, EMP_ID)

            unused = (await me.reauth(TO_IT)).json()["grant"]
            await me.owner.execute("UPDATE upmutok_auth.session SET token_hash=NULL, revoked_at=clock_timestamp() WHERE user_id=$1", EMP_ID)
            assert _refusal(await me.switch(TO_IT, unused)) == (401, "UNAUTHENTICATED")
            assert _refusal(await me.reauth(TO_IT)) == (401, "UNAUTHENTICATED")
            assert await me.state() == after
    asyncio.run(run())


def test_pack_reauth_refuses_an_employee_at_the_route(monkeypatch):
    """비밀번호가 맞아도 권한 없는 사원은 재인증 요청에서 막힘. 팩 조회와 전환도 같은 권한."""
    async def run():
        async with _signed_in(monkeypatch, "employee") as me:
            before = await me.state()
            for r in (await me.reauth(TO_ECOMMERCE), await me.switch(TO_ECOMMERCE, "x" * 43), await me.client.get(PACKS_URL)):
                assert _refusal(r) == (403, "ROLE_REQUIRED")
            assert await me.state() == before
    asyncio.run(run())


@pytest.mark.parametrize("role", ["admin", "dept_manager"])
def test_account_management_reauth_refuses_a_role_changed_meanwhile(monkeypatch, role):
    """계정 관리의 두 경로 모두: 권한을 정할 때 읽은 역할이 재인증 때 달라졌으면 비밀번호가 맞아도 막힘."""
    from rag_api.auth.login import COOKIE
    from rag_api.auth.managed_accounts import reconfirm
    from rag_shared.errors import ApiError

    async def run():
        async with _signed_in(monkeypatch, role) as me:
            request = SimpleNamespace(app=me.app, cookies={COOKIE: me.client.cookies[COOKIE]}, client=SimpleNamespace(host="127.0.0.1"))
            actor = {"user_id": EMP_ID, "role": role}
            await reconfirm(request, actor, me.secret, me.owner)
            await me.owner.execute("UPDATE user_account SET role='company_admin' WHERE user_id=$1", EMP_ID)
            with pytest.raises(ApiError) as refused:
                await reconfirm(request, actor, me.secret, me.owner)
            assert (refused.value.http_status, refused.value.code) == (403, "REAUTH_REQUIRED")
    asyncio.run(run())


def test_reauth_looks_at_the_role_only_when_the_caller_names_one(monkeypatch):
    """업무 팩은 역할을 넘기지 않으므로 전사 관리자도 본인 확인이 됨. `verify` 를 바로 불러도 같음."""
    from rag_api.auth.login import COOKIE, digest

    async def run():
        async with _signed_in(monkeypatch, "company_admin") as me:
            assert (await me.reauth(TO_ECOMMERCE)).status_code == 200
            await me.app.state.login_service.verify("emp_set", me.secret, "127.0.0.1", reauth=(EMP_ID, digest(me.client.cookies[COOKIE])))
    asyncio.run(run())
