"""용어 사전 관리 4경로 실제 `rag_app` 통합 시험(9경로 계획 C절 "시험", ontology_concepts.md 3 · 4절).

v2.4 덤프의 `rag_app` 은 `ontology_concept` 에 SELECT · INSERT · UPDATE(status, allowed_depts) 만 있음. 내용 열 UPDATE 는
증분 `20261221_01_rag_app_feedback_ontology_update` 를 시험 안에서 넣어 줌(`CONTENT_INCREMENT`, `integration_common.apply_increment`).
"""
import asyncio
import json
import logging
import uuid
from datetime import UTC, datetime

from fakes import settings_snapshot
from fastapi import Request
from integration_common import apply_increment
from test_api_rate_limits import http, isolated_db, role_pool

from rag_api import main as api_main
from rag_api.settings import ontology
from rag_api.shared.config import Config
from rag_shared.auth_context import AuthContext, get_auth_context
from rag_shared.dictionary_lock import lock_dictionary
from rag_shared.policy_settings import parse_setting

ADMIN_UID = uuid.UUID(int=3099)
CONCEPTS = "/admin/v1/ontology/concepts"
CONTENT_INCREMENT = "20261221_01_rag_app_feedback_ontology_update"
AUDITS = "SELECT detail_json::text FROM auth_audit_log WHERE action = 'dict_update' AND detail_json->>'concept_id' = $1 ORDER BY created_at"
WAITERS = ("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted"
           " AND database = (SELECT oid FROM pg_database WHERE datname = current_database())")


def _ctx(role, dept, *, principal="user"):
    if principal == "anonymous":
        return AuthContext(principal_type="anonymous", active_pack="it_service", snapshot_at=datetime.now(UTC))
    return AuthContext(principal_type="user", user_id=ADMIN_UID, status="ACTIVE", role=role, dept_code=dept,
                       active_pack="it_service", snapshot_at=datetime.now(UTC))


CONTEXTS = {
    "admin": _ctx("ADMIN", "COMMON"), "admin_hr": _ctx("ADMIN", "HR"), "admin_fin": _ctx("ADMIN", "FIN"),
    "chief": _ctx("COMPANY_ADMIN", "EXEC"), "fin": _ctx("DEPT_MANAGER", "FIN"), "hr": _ctx("DEPT_MANAGER", "HR"),
    "emp": _ctx("EMPLOYEE", "FIN"), "anon": _ctx(None, None, principal="anonymous"),
}


def _make_app(pool):
    app = api_main.create_app()
    app.state.pool = pool
    app.state.cfg = Config(database_url="postgresql://unused")
    app.state.active_pack = "it_service"

    async def auth(request: Request):
        return CONTEXTS[request.headers.get("x-actor", "admin")]

    app.dependency_overrides[get_auth_context] = auth
    return app


def _as(actor):
    return {"X-Actor": actor}


async def _seed(owner):
    await owner.execute("""
        INSERT INTO user_account (user_id, login_id, name, dept_code, role, status)
        VALUES ($1, 'ont_admin', '사전관리자', 'COMMON', 'admin', 'active') ON CONFLICT (user_id) DO NOTHING
    """, ADMIN_UID)
    await owner.execute("""
        INSERT INTO document (doc_id, title, doc_type, knowledge_pack, dept_owner, security_level, allowed_depts) VALUES
          ('ONT-C-001', '공통 사규', 'official_policy', 'base', 'FIN', 'C', ARRAY['ALL_EMP']),
          ('ONT-B-IT', '다른 팩 B급', 'official_policy', 'it_service', 'FIN', 'B', ARRAY['FIN']),
          ('ONT-A-HR', '인사 A급', 'official_policy', 'base', 'HR', 'A', ARRAY['HR']),
          ('ONT-GONE', '현행 판 없음', 'official_policy', 'base', 'FIN', 'C', ARRAY['ALL_EMP'])
    """)
    # 출처가 A급인 개념(트리거가 활성을 막아 꺼진 채)과 현행 판이 없어 꺼진 일반 개념
    await owner.execute("""
        INSERT INTO ontology_concept (concept_id, canonical_term, synonyms, description, dept_owner, related_doc_ids,
                                      security_level, allowed_depts, source_type, source_doc_id, is_active) VALUES
          ('CON-T-SRCA', '인사기밀용어', '{}', '설명', 'HR', '{}', 'B', ARRAY['HR'], 'pack', 'ONT-A-HR', FALSE),
          ('CON-T-GONE', '옛용어', '{}', '설명', 'FIN', '{}', 'C', ARRAY['ALL_EMP'], 'pack', 'ONT-GONE', FALSE),
          ('CON-T-REL', '관련시험어', ARRAY['관련동의어'], '설명', 'COMMON', ARRAY['ONT-A-HR', 'ONT-C-001'],
           'C', ARRAY['ALL_EMP'], 'manual', NULL, TRUE),
          ('CON-T-B', '비급시험어', '{}', '설명', 'HR', '{}', 'B', ARRAY['HR'], 'manual', NULL, TRUE)
    """)


def _err(res, status, code, reason=None):
    assert res.status_code == status, res.text
    body = res.json()["error"]
    assert body["code"] == code
    if reason is not None:
        assert body["detail"]["reason"] == reason
    return body


async def _audits(owner, concept_id):
    return [json.loads(r[0]) for r in await owner.fetch(AUDITS, concept_id)]


async def _wait_lock_waiters(owner, n):
    """이 DB 에서 권고 잠금(사전 잠금)을 기다리는 요청이 n 개가 될 때까지(5초)."""
    for _ in range(100):
        if await owner.fetchval(WAITERS) == n:
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"사전 잠금을 기다리는 요청이 {n}개가 아님: {await owner.fetchval(WAITERS)}")


def test_create_list_conflicts_revoke_and_reload_as_real_rag_app():
    async def run():
        async with isolated_db() as db:
            owner = db.owner
            await _seed(owner)
            ontology._current = None
            await ontology.reload_if_changed(owner)
            async with role_pool(db, "rag_app") as pool, http(app := _make_app(pool)) as client:
                assert await pool.fetchval("SELECT session_user") == "rag_app"
                assert not await owner.fetchval("SELECT has_column_privilege('rag_app','ontology_concept','synonyms','UPDATE')")
                # 권한: 비로그인 401, ADMIN 밖 403
                _err(await client.get(CONCEPTS, headers=_as("anon")), 401, "UNAUTHENTICATED")
                for actor in ("emp", "fin"):
                    _err(await client.get(CONCEPTS, headers=_as(actor)), 403, "ROLE_REQUIRED")

                body = {"concept_id": "CON-T-001", "canonical_term": " 시험결재문서 ", "synonyms": ["시결", "시결", "시험결재문서", "SG"],
                        "description": "재무팀 010-1234-5678 로 문의", "term_type": "form", "dept_owner": "FIN",
                        "related_doc_ids": ["ONT-C-001", "ONT-B-IT"]}
                _err(await client.post(CONCEPTS, json=body), 422, "VALIDATION_FAILED")  # COMMON ADMIN 은 FIN 전용 B급 관련 문서를 못 붙임(12-31 사용자)
                created = await client.post(CONCEPTS, json=body, headers=_as("admin_fin"))
                assert created.status_code == 201, created.text
                assert created.headers["cache-control"] == "private, no-store"
                c = created.json()
                mode = await owner.fetchval(
                    "SELECT dict_version FROM ontology_concept WHERE status = 'approved' AND is_active AND concept_id <> 'CON-T-001'"
                    " GROUP BY dict_version ORDER BY count(*) DESC, dict_version DESC LIMIT 1")
                assert (c["canonical_term"], c["synonyms"], c["allowed_depts"], c["security_level"]) == (
                    "시험결재문서", ["시결", "SG"], ["ALL_EMP"], "C")
                assert (c["status"], c["is_active"], c["source_type"], c["source_doc_id"], c["dict_version"]) == (
                    "approved", True, "manual", None, mode)
                assert c["related_doc_ids"] == ["ONT-C-001", "ONT-B-IT"]  # 다른 팩의 B급도 보임
                assert "010-1234-5678" not in c["description"] and c["warnings"] == ["WARN:PII_IN_REASON"]
                [audit] = await _audits(owner, "CON-T-001")
                assert (audit["op"], audit["before"], audit["trace_id"]) == ("create", None, c["trace_id"])
                assert audit["after"]["synonyms"] == ["시결", "SG"] and "010-1234-5678" not in json.dumps(audit, ensure_ascii=False)

                # 5초 지문 재적재가 새 개념을 올림(주기 함수는 test_ontology_periodic_reload)
                assert await ontology.reload_if_changed(owner) is True
                assert any(x.concept_id == "CON-T-001" for x in ontology.current().concepts)

                # 입력 검사 422(error.field) · 개인정보 400
                for bad, field in ((body | {"concept_id": "CON-T-002", "related_doc_ids": ["ONT-A-HR"]}, "related_doc_ids"),
                                   (body | {"concept_id": "CON-T-002", "related_doc_ids": ["NOPE"]}, "related_doc_ids"),
                                   (body | {"concept_id": "con-t-002"}, "concept_id"),
                                   (body | {"concept_id": "CON-T-002", "dept_owner": "GHOST"}, "dept_owner"),
                                   (body | {"concept_id": "CON-T-002", "security_level": "B"}, "allowed_depts"),
                                   (body | {"concept_id": "CON-T-002", "allowed_depts": ["FIN"]}, "allowed_depts"),
                                   (body | {"concept_id": "CON-T-002", "description": "줄\n바꿈"}, "description")):
                    assert _err(await client.post(CONCEPTS, json=bad), 422, "VALIDATION_FAILED")["field"] == field
                for bad in (body | {"security_level": "A"}, body | {"dept_owner": None}, body | {"status": "approved"}):
                    _err(await client.post(CONCEPTS, json=bad | {"concept_id": "CON-T-002"}), 422, "VALIDATION_FAILED")
                pii = await client.post(CONCEPTS, json=body | {"concept_id": "CON-T-002", "description": "카드 4111-1111-1111-1111"})
                assert _err(pii, 400, "VALIDATION_FAILED")["field"] == "description"

                # 충돌: 같은 ID(회수 포함) · 같은 열람의 표기(공백 · 대소문자 무시). 열람이 다르면 같은 표기 가능
                assert _err(await client.post(CONCEPTS, json=body, headers=_as("admin_fin")), 409, "CONFLICT")["detail"] == {"reason": "CONCEPT_EXISTS"}
                clash = await client.post(CONCEPTS, json={"concept_id": "CON-T-003", "canonical_term": "새 용어",
                                                          "synonyms": ["시험 결재문서"], "description": "d"})
                assert _err(clash, 409, "CONFLICT")["detail"] == {"reason": "TERM_CONFLICT", "term": "시험 결재문서",
                                                                  "concept_id": "CON-T-001"}
                _err(await client.post(CONCEPTS, json={"concept_id": "CON-T-003", "canonical_term": "시험결재문서",
                                                       "description": "d", "security_level": "B", "allowed_depts": ["HR"]}),
                     422, "VALIDATION_FAILED")  # COMMON ADMIN 은 HR 전용 B급 개념을 만들 수 없음
                other_acl = await client.post(CONCEPTS, json={"concept_id": "CON-T-003", "canonical_term": "시험결재문서",
                                                              "description": "d", "security_level": "B", "allowed_depts": ["HR"]},
                                              headers=_as("admin_hr"))
                assert other_acl.status_code == 201, other_acl.text

                # 같은 표기 동시 추가: owner 가 사전 잠금을 쥔 동안 두 요청 모두 잠금에서 기다려야 하고(잠금을 빼면 여기서 실패),
                # 놓으면 줄 서서 하나만
                racers = [{"concept_id": f"CON-T-RACE{i}", "canonical_term": "동시표기", "description": "d"} for i in (1, 2)]
                async with owner.transaction():
                    await lock_dictionary(owner, shared=False)
                    tasks = [asyncio.create_task(client.post(CONCEPTS, json=r)) for r in racers]
                    await _wait_lock_waiters(owner, len(tasks))
                results = await asyncio.gather(*tasks)
                assert sorted(r.status_code for r in results) == [201, 409]
                assert await owner.fetchval("SELECT count(*) FROM ontology_concept WHERE canonical_term = '동시표기'") == 1

                # 추가 기본값은 요청 때 설정 ontology_policy.create_defaults(C11): 빠진 용어 종류 · 등급을 설정 값으로, 보낸 값은 그대로
                app.state.settings_snapshot = settings_snapshot(ontology_policy=parse_setting(
                    "ontology_policy", {"create_defaults": {"term_type": "form", "security_level": "D"}}))
                made = await client.post(CONCEPTS, json={"concept_id": "CON-T-DEF", "canonical_term": "기본값용어", "description": "d"})
                assert made.status_code == 201, made.text
                assert (made.json()["term_type"], made.json()["security_level"], made.json()["allowed_depts"]) == ("form", "D", ["PUBLIC"])
                sent = await client.post(CONCEPTS, json={"concept_id": "CON-T-DEF2", "canonical_term": "보낸값용어", "description": "d",
                                                         "term_type": "jargon", "security_level": "C"})
                assert (sent.json()["term_type"], sent.json()["security_level"]) == ("jargon", "C")
                del app.state.settings_snapshot

                # 목록: concept_id 순, q 는 대표어 · 동의어(대소문자 무시), status · knowledge_pack
                listed = await client.get(CONCEPTS, params={"q": "sg"})
                assert listed.headers["cache-control"] == "private, no-store"
                assert [x["concept_id"] for x in listed.json()["concepts"]] == ["CON-T-001"]
                assert [x["concept_id"] for x in (await client.get(CONCEPTS, params={"q": "결재문서"})).json()["concepts"]] == [
                    "CON-T-001"]
                assert [x["concept_id"] for x in (await client.get(CONCEPTS, params={"q": "결재문서"},
                                                                   headers=_as("admin_hr"))).json()["concepts"]] == [
                    "CON-T-001", "CON-T-003"]
                packs = (await client.get(CONCEPTS, params={"knowledge_pack": "it_service"})).json()["concepts"]
                assert all(x["knowledge_pack"] == "it_service" for x in packs)
                _err(await client.get(CONCEPTS, params={"status": "deleted"}), 422, "VALIDATION_FAILED")

                # 회수: status 만(is_active 는 true 그대로, v2.4 에 끄는 트리거 없음), 감사 reason 은 가림, 다시 회수 · 수정 409, 없는 개념 404
                revoked = await client.post(f"{CONCEPTS}/CON-T-001/revoke", json={"reason": "담당 010-1234-5678 요청"})
                assert revoked.status_code == 200, revoked.text
                assert (revoked.json()["status"], revoked.json()["warnings"]) == ("revoked", ["WARN:PII_IN_REASON"])
                assert revoked.json()["is_active"] is True and await owner.fetchval(
                    "SELECT is_active FROM ontology_concept WHERE concept_id = 'CON-T-001'") is True
                last = (await _audits(owner, "CON-T-001"))[-1]
                assert (last["op"], last["before"], last["after"]) == ("revoke", {"status": "approved"}, {"status": "revoked"})
                assert "010-1234-5678" not in last["reason"]
                assert await ontology.reload_if_changed(owner) is True
                assert not any(x.concept_id == "CON-T-001" for x in ontology.current().concepts)
                _err(await client.post(f"{CONCEPTS}/CON-T-001/revoke"), 409, "CONFLICT", "CONCEPT_REVOKED")
                _err(await client.patch(f"{CONCEPTS}/CON-T-001", json={"allowed_depts": ["ALL_EMP"]}), 409, "CONFLICT",
                     "CONCEPT_REVOKED")
                assert _err(await client.post(f"{CONCEPTS}/CON-NOPE/revoke"), 404, "NOT_FOUND")["message"] == "개념을 찾을 수 없습니다."
                assert len(await _audits(owner, "CON-T-001")) == 2

    asyncio.run(run())


def test_grade_a_source_is_hidden_and_hidden_related_ids_are_kept():
    async def run():
        async with isolated_db() as db:
            owner = db.owner
            await _seed(owner)
            await apply_increment(owner, CONTENT_INCREMENT)
            async with role_pool(db, "rag_app") as pool, http(_make_app(pool)) as client:
                ids = [x["concept_id"] for x in (await client.get(CONCEPTS)).json()["concepts"]]
                assert "CON-T-SRCA" not in ids and "CON-T-GONE" in ids  # 출처 A급만 숨김, 현행 판 없어 꺼진 개념은 보임
                rel = next(x for x in (await client.get(CONCEPTS)).json()["concepts"] if x["concept_id"] == "CON-T-REL")
                assert rel["related_doc_ids"] == ["ONT-C-001"]
                # 기본값에서 HR 소속 ADMIN 도 A급 출처 · 관련 문서를 못 보고, 전사 관리자만 봄
                hr = (await client.get(CONCEPTS, headers=_as("admin_hr"))).json()["concepts"]
                assert "CON-T-SRCA" not in [x["concept_id"] for x in hr]
                assert next(x for x in hr if x["concept_id"] == "CON-T-REL")["related_doc_ids"] == ["ONT-C-001"]
                chief = (await client.get(CONCEPTS, headers=_as("chief"))).json()["concepts"]
                assert "CON-T-SRCA" in [x["concept_id"] for x in chief]
                assert next(x for x in chief if x["concept_id"] == "CON-T-REL")["related_doc_ids"] == ["ONT-A-HR", "ONT-C-001"]

                # 숨긴 개념: 수정 · 회수 404, 같은 ID 추가 409(다른 정보 없음)
                _err(await client.patch(f"{CONCEPTS}/CON-T-SRCA", json={"description": "x"}), 404, "NOT_FOUND")
                _err(await client.post(f"{CONCEPTS}/CON-T-SRCA/revoke"), 404, "NOT_FOUND")
                dup = await client.post(CONCEPTS, json={"concept_id": "CON-T-SRCA", "canonical_term": "x", "description": "d"})
                assert _err(dup, 409, "CONFLICT")["detail"] == {"reason": "CONCEPT_EXISTS"}

                # 관련 문서 통째로 바꾸기: 못 보는 A급 저장값은 앞자리에 보존, 응답에서는 뺌, 감사는 저장값 그대로
                patched = await client.patch(f"{CONCEPTS}/CON-T-REL", json={"related_doc_ids": ["ONT-B-IT", "ONT-C-001"]}, headers=_as("admin_fin"))
                assert patched.status_code == 200, patched.text
                assert patched.json()["related_doc_ids"] == ["ONT-B-IT", "ONT-C-001"]
                assert await owner.fetchval("SELECT related_doc_ids FROM ontology_concept WHERE concept_id = 'CON-T-REL'") == [
                    "ONT-A-HR", "ONT-B-IT", "ONT-C-001"]
                [audit] = await _audits(owner, "CON-T-REL")
                assert audit["before"] == {"related_doc_ids": ["ONT-A-HR", "ONT-C-001"]}
                assert audit["after"] == {"related_doc_ids": ["ONT-A-HR", "ONT-B-IT", "ONT-C-001"]}
                # 출처 문서가 있는 개념은 열람 값을 못 고침
                bad = await client.patch(f"{CONCEPTS}/CON-T-GONE", json={"security_level": "D"})
                assert _err(bad, 422, "VALIDATION_FAILED")["field"] == "security_level"

    asyncio.run(run())


def test_patch_content_without_privilege_is_503_and_rolls_back(caplog):
    async def run():
        async with isolated_db() as db:
            owner = db.owner
            await _seed(owner)
            async with role_pool(db, "rag_app") as pool, http(_make_app(pool)) as client:
                url = f"{CONCEPTS}/CON-T-B"
                hr = _as("admin_hr")
                # 내용 열 권한 없음: 503 + 변경 · 감사 없음 + 운영 로그
                with caplog.at_level(logging.ERROR):
                    r = await client.patch(url, json={"synonyms": ["새말"], "allowed_depts": ["HR", "FIN"]}, headers=hr)
                assert "용어 사전 수정 권한" in _err(r, 503, "SERVICE_UNAVAILABLE")["message"]
                assert any(getattr(x, "event", None) == "db.privilege_missing" for x in caplog.records)
                row = await owner.fetchrow("SELECT synonyms, allowed_depts FROM ontology_concept WHERE concept_id = 'CON-T-B'")
                assert (row["synonyms"], row["allowed_depts"]) == ([], ["HR"]) and await _audits(owner, "CON-T-B") == []

                # 지금 권한(allowed_depts)만 바꾸는 수정 · 바뀐 것 없는 수정은 권한 없어도 200
                ok = await client.patch(url, json={"allowed_depts": ["HR", "FIN"]}, headers=hr)
                assert ok.status_code == 200 and ok.json()["allowed_depts"] == ["HR", "FIN"]
                for same in ({"allowed_depts": ["HR", "FIN"]}, {}, {"security_level": "B", "dept_owner": "HR"}):
                    assert (await client.patch(url, json=same, headers=hr)).status_code == 200
                [audit] = await _audits(owner, "CON-T-B")
                assert (audit["op"], audit["before"], audit["after"]) == (
                    "update", {"allowed_depts": ["HR"]}, {"allowed_depts": ["HR", "FIN"]})
                _err(await client.patch(url, json={"status": "revoked"}, headers=hr), 422, "VALIDATION_FAILED")
                _err(await client.patch(url, json={"dept_owner": None}, headers=hr), 422, "VALIDATION_FAILED")

                # 증분 권한을 주면 200, 바뀐 필드만 감사
                await apply_increment(owner, CONTENT_INCREMENT)
                r = await client.patch(url, json={"synonyms": ["새말"], "description": "새 설명"}, headers=hr)
                assert r.status_code == 200 and r.json()["synonyms"] == ["새말"]
                last = (await _audits(owner, "CON-T-B"))[-1]
                assert last["before"] == {"synonyms": [], "description": "설명"}
                assert last["after"] == {"synonyms": ["새말"], "description": "새 설명"}

                # 설명 개인정보 두 단계(추가와 같음): 치명 400 + error.field, 연락처는 가려 저장 + 경고, 감사에도 원문 없음
                card = await client.patch(url, json={"description": "카드 4111-1111-1111-1111"}, headers=hr)
                assert _err(card, 400, "VALIDATION_FAILED")["field"] == "description"
                assert len(await _audits(owner, "CON-T-B")) == 2
                warn = await client.patch(url, json={"description": "담당 010-1234-5678"}, headers=hr)
                assert warn.status_code == 200 and warn.json()["warnings"] == ["WARN:PII_IN_REASON"], warn.text
                masked = warn.json()["description"]
                assert "010-1234-5678" not in masked
                assert "010-1234-5678" not in json.dumps(await _audits(owner, "CON-T-B"), ensure_ascii=False)

                # 감사를 못 쓰면 바꾼 것도 되돌림(500, 503 아님): 수정 · 추가 · 회수
                await owner.execute("REVOKE INSERT (action) ON auth_audit_log FROM rag_app")
                try:
                    _err(await client.patch(url, json={"description": "감사 실패"}, headers=hr), 500, "INTERNAL_ERROR")
                    _err(await client.post(CONCEPTS, json={"concept_id": "CON-T-NOAUDIT", "canonical_term": "감사없음",
                                                           "description": "d"}, headers=hr), 500, "INTERNAL_ERROR")
                    _err(await client.post(f"{url}/revoke", json={"reason": "감사 실패"}, headers=hr), 500, "INTERNAL_ERROR")
                finally:
                    await owner.execute("GRANT INSERT (action) ON auth_audit_log TO rag_app")
                row = await owner.fetchrow("SELECT description, status FROM ontology_concept WHERE concept_id = 'CON-T-B'")
                assert (row["description"], row["status"]) == (masked, "approved")
                assert not await owner.fetchval("SELECT EXISTS (SELECT 1 FROM ontology_concept WHERE concept_id = 'CON-T-NOAUDIT')")

    asyncio.run(run())


def test_ontology_admin_follows_requesters_view_range():
    """고칠 것 5번(12-31 사용자, #237 검토 4): 인사팀 시스템 관리자는 재무팀 전용 B급 출처 개념 · 관련 문서를 못 보고,
    인사팀 B급 · A급 출처 개념은 봄. 회사가 `all` 을 주면 다시 보고, 전사 관리자는 모두 봄."""
    async def run():
        async with isolated_db() as db:
            owner = db.owner
            await _seed(owner)
            await apply_increment(owner, CONTENT_INCREMENT)
            await owner.execute("""
                INSERT INTO document (doc_id, title, doc_type, knowledge_pack, dept_owner, security_level, allowed_depts)
                VALUES ('ONT-B-HR', '인사 B급', 'official_policy', 'base', 'HR', 'B', ARRAY['HR'])
            """)
            await owner.execute("""
                INSERT INTO ontology_concept (concept_id, canonical_term, synonyms, description, dept_owner, related_doc_ids,
                                              security_level, allowed_depts, source_type, source_doc_id, is_active) VALUES
                  ('CON-T-FINB', '재무전용용어', '{}', '설명', 'FIN', ARRAY['ONT-B-IT', 'ONT-C-001'], 'B', ARRAY['FIN'], 'pack', 'ONT-B-IT', TRUE),
                  ('CON-T-FINB-NOSRC', '재무수동용어', ARRAY['재무약어'], '기밀설명', 'FIN', '{}', 'B', ARRAY['FIN'], 'manual', NULL, TRUE),
                  ('CON-T-FINB-NARROW', '재무좁은용어', '{}', '좁은설명', 'FIN', '{}', 'B', ARRAY['FIN'], 'pack', 'ONT-C-001', TRUE),
                  ('CON-T-HRB', '인사전용용어', '{}', '설명', 'HR', ARRAY['ONT-B-HR', 'ONT-B-IT'], 'B', ARRAY['HR'], 'pack', 'ONT-B-HR', TRUE)
            """)
            async with role_pool(db, "rag_app") as pool, http(app := _make_app(pool)) as client:
                hr = (await client.get(CONCEPTS, headers=_as("admin_hr"))).json()["concepts"]
                hr_ids = {x["concept_id"] for x in hr}
                assert not ({"CON-T-FINB", "CON-T-FINB-NOSRC", "CON-T-FINB-NARROW", "CON-T-SRCA"} & hr_ids) and "CON-T-HRB" in hr_ids
                assert next(x for x in hr if x["concept_id"] == "CON-T-HRB")["related_doc_ids"] == ["ONT-B-HR"]
                for hidden_id in ("CON-T-FINB", "CON-T-FINB-NOSRC", "CON-T-FINB-NARROW"):
                    _err(await client.patch(f"{CONCEPTS}/{hidden_id}", json={"description": "수정"}, headers=_as("admin_hr")), 404, "NOT_FOUND")
                _err(await client.post(CONCEPTS, json={"concept_id": "CON-T-X", "canonical_term": "x", "description": "d",
                                                       "related_doc_ids": ["ONT-B-IT"]}, headers=_as("admin_hr")), 422, "VALIDATION_FAILED")

                # 회사가 ADMIN 에게 all 을 주면 FIN B급 개념(출처 유무 · 출처보다 좁은 개념 포함) · 관련 문서가 다시 열림
                app.state.settings_snapshot = settings_snapshot(document_view_permissions=parse_setting(
                    "document_view_permissions", {"rules": [{"who": {"roles": ["ADMIN"]}, "allowed_depts": "all"}], "hide_answers_citing_levels": []}))
                hr_all = (await client.get(CONCEPTS, headers=_as("admin_hr"))).json()["concepts"]
                assert {"CON-T-FINB", "CON-T-FINB-NOSRC", "CON-T-FINB-NARROW"} <= {x["concept_id"] for x in hr_all}
                assert next(x for x in hr_all if x["concept_id"] == "CON-T-HRB")["related_doc_ids"] == ["ONT-B-HR", "ONT-B-IT"]
                del app.state.settings_snapshot

                # 전사 관리자는 모두 봄
                chief = (await client.get(CONCEPTS, headers=_as("chief"))).json()["concepts"]
                assert {"CON-T-FINB", "CON-T-FINB-NOSRC", "CON-T-FINB-NARROW", "CON-T-HRB", "CON-T-SRCA"} <= {x["concept_id"] for x in chief}

    asyncio.run(run())


def test_create_or_update_into_unseen_acl_is_422_with_no_db_or_audit_change():
    """검토 6 P3: 본인이 볼 수 없게 되는 범위로 개념을 만들거나 고치면 422 allowed_depts, DB 변경 0, 감사 0."""
    async def run():
        async with isolated_db() as db:
            owner = db.owner
            await _seed(owner)
            async with role_pool(db, "rag_app") as pool, http(_make_app(pool)) as client:
                audit_before = await owner.fetchval("SELECT count(*) FROM auth_audit_log WHERE action = 'dict_update'")
                # 1) HR ADMIN 이 FIN 전용 B급 개념 생성 시도 → 422 allowed_depts, DB 행 0, 감사 0
                c_err = _err(
                    await client.post(
                        CONCEPTS,
                        json={"concept_id": "CON-UNSEEN-NEW", "canonical_term": "재무불가어", "description": "설명",
                              "security_level": "B", "allowed_depts": ["FIN"]},
                        headers=_as("admin_hr"),
                    ),
                    422, "VALIDATION_FAILED",
                )
                assert c_err["field"] == "allowed_depts"
                assert not await owner.fetchval("SELECT EXISTS (SELECT 1 FROM ontology_concept WHERE concept_id = 'CON-UNSEEN-NEW')")
                assert await owner.fetchval("SELECT count(*) FROM auth_audit_log WHERE action = 'dict_update'") == audit_before

                # 2) HR ADMIN 이 자기 부서 B급 개념(CON-T-B)을 FIN 전용으로 수정 시도 → 422 allowed_depts, DB 그대로, 감사 0
                u_err = _err(
                    await client.patch(f"{CONCEPTS}/CON-T-B", json={"allowed_depts": ["FIN"]}, headers=_as("admin_hr")),
                    422, "VALIDATION_FAILED",
                )
                assert u_err["field"] == "allowed_depts"
                assert await owner.fetchval("SELECT allowed_depts FROM ontology_concept WHERE concept_id = 'CON-T-B'") == ["HR"]
                assert await owner.fetchval("SELECT count(*) FROM auth_audit_log WHERE action = 'dict_update'") == audit_before

                # 3) 전사 관리자는 동일 요청 모두 성공
                ok_c = await client.post(
                    CONCEPTS,
                    json={"concept_id": "CON-UNSEEN-NEW", "canonical_term": "재무불가어", "description": "설명",
                          "security_level": "B", "allowed_depts": ["FIN"]},
                    headers=_as("chief"),
                )
                assert ok_c.status_code == 201, ok_c.text
                ok_u = await client.patch(f"{CONCEPTS}/CON-T-B", json={"allowed_depts": ["FIN"]}, headers=_as("chief"))
                assert ok_u.status_code == 200 and ok_u.json()["allowed_depts"] == ["FIN"]

    asyncio.run(run())
