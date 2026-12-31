"""OJT 추천 질문 조회(GET /api/v1/ojt/questions) 실권한 rag_app 통합 시험(설정 계획 v0.2 4절 B · 5절)."""
import asyncio
import json
from datetime import UTC, datetime
from uuid import UUID

import yaml
from fakes import tiny_tokenizer_path, tiny_tokenizer_sha256
from test_api_rate_limits import KEY, http, isolated_db, sample

from rag_api import main
from rag_api.auth.context import AuthContext
from rag_shared.errors import ApiError
from rag_shared.rate_settings import startup_settings

URL = "/api/v1/ojt/questions"
QA_URL = "/api/v1/qa/answers"
NOW = datetime(2026, 12, 9, tzinfo=UTC)
UID = UUID("00000000-0000-0000-0000-000000000201")


def _ctx(actor: str) -> AuthContext:
    base = {"active_pack": "it_service", "snapshot_at": NOW}
    if actor == "anonymous":
        return AuthContext(principal_type="anonymous", **base)
    if actor == "system":
        return AuthContext(principal_type="system", **base)
    if actor in ("PENDING", "REVISION_REQ", "REJECTED"):
        return AuthContext(principal_type="user", user_id=UID, status=actor, role=None, dept_code=None, **base)
    if actor == "no_dept":
        return AuthContext(principal_type="user", user_id=UID, status="ACTIVE", role="EMPLOYEE", dept_code=None, **base)
    if actor == "unknown_dept":
        return AuthContext(principal_type="user", user_id=UID, status="ACTIVE", role="EMPLOYEE", dept_code="NO_SUCH", **base)
    if actor == "pln_extra_sls":
        return AuthContext(principal_type="user", user_id=UID, status="ACTIVE", role="EMPLOYEE",
                           dept_code="PLN", extra_depts=["SLS"], **base)
    if actor == "bad_obj":
        return AuthContext(principal_type="user", user_id=UID, status="ACTIVE", role="EMPLOYEE", dept_code="T_OBJ", **base)
    if actor == "bad_mix":
        return AuthContext(principal_type="user", user_id=UID, status="ACTIVE", role="EMPLOYEE", dept_code="T_MIX", **base)
    if actor == "missing_status":
        return AuthContext.model_construct(principal_type="user", user_id=UID, status=None, role="EMPLOYEE",
                                           dept_code="FIN", extra_depts=[], **base)
    # 네 승인 역할 모두 FIN 주 부서로 확인
    return AuthContext(principal_type="user", user_id=UID, status="ACTIVE", role=actor, dept_code="FIN", **base)


def test_ojt_questions_real_rag_app_matches_qa_suggested_and_keeps_audit_and_rate_zero(monkeypatch, tmp_path):
    policy_file = tmp_path / "ojt-limits.yaml"
    policy_file.write_text(yaml.safe_dump(sample(burst=5, day=10, minute_seconds=3600).model_dump(mode="json")))
    for key, value in {
        "VECTOR_CHANNEL_ENABLED": "false",
        "EMBED_BASE_URL": "http://127.0.0.1:1/v1",
        "EMBED_TOKENIZER_PATH": tiny_tokenizer_path(),
        "EMBED_TOKENIZER_SHA256": tiny_tokenizer_sha256(),
        "LLM_BASE_URL": "",
        "RAG_API_LIMITS_FILE": str(policy_file),
        "RAG_RATE_LIMIT_KEY": KEY.hex(),
    }.items():
        monkeypatch.setenv(key, value)
    startup_settings.cache_clear()

    async def resolver(request):
        actor = request.headers.get("x-ojt-actor", "anonymous")
        if actor == "expired":
            raise ApiError(401, "UNAUTHENTICATED", "만료된 토큰")
        if actor == "inactive":
            raise ApiError(403, "ACCOUNT_INACTIVE", "중지된 계정")
        return _ctx(actor)

    async def run():
        async with isolated_db() as db:
            owner = db.owner
            await owner.execute("""
                GRANT SELECT ON department, ontology_concept, chunk, document_version, document,
                                law_reference, law_chunk, knowledge_assertion TO rag_app;
                INSERT INTO department (dept_code, default_name, layer_group, ad_group_name, is_active,
                                        ojt_questions_json, pack_labels_json)
                VALUES ('T_OBJ', '객체오류부서', 'common', 'grp_t_obj', true, '{"bad": 1}'::jsonb, '{}'::jsonb),
                       ('T_MIX', '혼합오류부서', 'common', 'grp_t_mix', true, '["정상", 123]'::jsonb, '{}'::jsonb);
            """)
            fin_ojt = json.loads(await owner.fetchval("SELECT ojt_questions_json::text FROM department WHERE dept_code = 'FIN'"))
            pln_ojt = json.loads(await owner.fetchval("SELECT ojt_questions_json::text FROM department WHERE dept_code = 'PLN'"))
            pub_ojt = json.loads(await owner.fetchval(
                "SELECT setting_value::text FROM system_setting WHERE setting_key = 'public_ojt_questions'"
            ))
            assert fin_ojt and pln_ojt and fin_ojt != pln_ojt and len(pub_ojt) == 4

            await owner.execute("INSERT INTO user_account (user_id, login_id, name, status) VALUES ($1, 'ojt', 'ojt', 'active')", UID)  # 역할 · 부서는 _ctx 가 정함

            monkeypatch.setenv("DATABASE_URL", db.dsn("rag_app"))
            app = main.create_app(auth_resolver=resolver)
            async with app.router.lifespan_context(app), http(app) as client:
                assert tuple(await app.state.pool.fetchrow("SELECT session_user, current_user")) == ("rag_app", "rag_app")
                audit_before = await owner.fetchval("SELECT count(*) FROM auth_audit_log")

                # 네 승인 역할 모두 주 부서 FIN 질문과 동일한 문구·순서
                for role in ("ADMIN", "DEPT_MANAGER", "EMPLOYEE", "NEW_HIRE"):
                    res = await client.get(URL, headers={"x-ojt-actor": role})
                    assert res.status_code == 200, res.text
                    assert res.headers["Cache-Control"] == "private, no-store"
                    body = res.json()
                    assert body["trace_id"].startswith("ojt-")
                    assert body["audience"] == "department" and body["dept_code"] == "FIN" and body["questions"] == fin_ojt

                # 주 부서 PLN + 겸직 SLS + URL ?dept_code=SLS → PLN 질문 유지
                res_pln = await client.get(URL, params={"dept_code": "SLS"}, headers={"x-ojt-actor": "pln_extra_sls"})
                assert res_pln.status_code == 200 and res_pln.headers["Cache-Control"] == "private, no-store"
                assert res_pln.json()["audience"] == "department" and res_pln.json()["dept_code"] == "PLN"
                assert res_pln.json()["questions"] == pln_ojt

                # 주 부서 없음 · 미등록 부서 · 잘못된 JSONB(객체/혼합 배열)
                for actor, expected_dept in (("no_dept", None), ("unknown_dept", "NO_SUCH"), ("bad_obj", "T_OBJ"), ("bad_mix", "T_MIX")):
                    r = await client.get(URL, headers={"x-ojt-actor": actor})
                    assert r.status_code == 200 and r.headers["Cache-Control"] == "private, no-store"
                    assert r.json()["audience"] == "department" and r.json()["dept_code"] == expected_dept
                    assert r.json()["questions"] == [] and r.json()["trace_id"].startswith("ojt-")

                # 비로그인 · system · 승인 전 · 거절 → public (시드 4선 반환)
                for actor in ("anonymous", "system", "PENDING", "REVISION_REQ", "REJECTED"):
                    r = await client.get(URL, headers={"x-ojt-actor": actor})
                    assert r.status_code == 200 and r.headers["Cache-Control"] == "private, no-store"
                    assert r.json()["audience"] == "public" and r.json()["dept_code"] is None
                    assert r.json()["questions"] == pub_ojt and r.json()["trace_id"].startswith("ojt-")

                # 인증 오류(401 · 403) 및 상태 확인 실패(503)
                for actor, status, code in (("expired", 401, "UNAUTHENTICATED"),
                                            ("inactive", 403, "ACCOUNT_INACTIVE"),
                                            ("missing_status", 503, "SERVICE_UNAVAILABLE")):
                    r = await client.get(URL, headers={"x-ojt-actor": actor})
                    assert r.status_code == status and r.headers["Cache-Control"] == "no-store"
                    assert r.json()["error"]["code"] == code and r.json()["error"]["trace_id"].startswith("ojt-")

                # OJT 조회 전체 동안 감사 행 및 D1 호출 한도 카운터 증가량 0
                assert await owner.fetchval("SELECT count(*) FROM auth_audit_log") == audit_before
                assert await owner.fetchval("SELECT count(*) FROM api_rate.counter") == 0

                await owner.execute("INSERT INTO user_account (user_id, login_id, email, name) VALUES ($1, 'ojt', 'ojt@example.invalid', 'ojt') ON CONFLICT (user_id) DO NOTHING", UID)  # 답변의 감사가 가리킴
                # 같은 FIN 사용자의 QA 근거 부족 응답 suggested_questions 와 문구·순서 일치 대조
                qa_res = await client.post(QA_URL, json={"question": "회사 근처 점심 맛집 추천해 줘"},
                                           headers={"x-ojt-actor": "EMPLOYEE"})
                assert qa_res.status_code == 200 and qa_res.json()["result"] == "insufficient_evidence"
                assert qa_res.json()["suggested_questions"] == fin_ojt

    try:
        asyncio.run(run())
    finally:
        startup_settings.cache_clear()
