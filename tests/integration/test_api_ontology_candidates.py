"""사전 후보 검수 4경로 실제 `rag_app` 통합 시험(정책 설정화 계획 2.1 "시험").

후보는 야간 LLM 작업 · 부서 관리자 요청이 넣는 `review_task` 행이라 여기서는 소유자 연결로 직접 넣는다. `rag_app` 의
`review_task` 결정 열 UPDATE 는 우리 증분 `20261209_01_review_task_update_grant`, 개념 내용 열 UPDATE 는 증분
`20261221_01_rag_app_feedback_ontology_update`(`CONTENT_INCREMENT`).
"""
import asyncio
import json

from fakes import settings_snapshot
from feature_rules import without
from integration_common import apply_increment
from test_api_ontology_admin import ADMIN_UID, CONTENT_INCREMENT, WAITERS, _as, _audits, _err, _make_app, _seed
from test_api_rate_limits import http, isolated_db, role_pool

from rag_shared.concept_candidates import candidate_key
from rag_shared.dictionary_lock import lock_dictionary
from rag_shared.policy_settings import parse_setting

TASKS = "/admin/v1/ontology/candidates"


async def _doc(owner, doc_id, level, depts):
    """현행 판이 있는 출처 문서."""
    await owner.execute("INSERT INTO document (doc_id, title, doc_type, knowledge_pack, dept_owner, security_level, allowed_depts)"
                        " VALUES ($1, '후보 출처', 'official_policy', 'base', 'FIN', $2, $3)", doc_id, level, depts)
    vid = await owner.fetchval("INSERT INTO document_version (doc_id, doc_version, raw_markdown, content_hash, version_status)"
                               " VALUES ($1, 'v1', '-', $2, 'active') RETURNING version_id", doc_id, "0" * 64)
    await owner.execute("UPDATE document SET current_version_id = $1 WHERE doc_id = $2", vid, doc_id)


async def _task(owner, task_type, target_id, payload, *, target_type="concept", reason=None):
    return str(await owner.fetchval(
        "INSERT INTO review_task (task_type, target_type, target_id, reason, payload_json) VALUES ($1, $2, $3, $4, $5::jsonb)"
        " RETURNING task_id", task_type, target_type, target_id, reason, json.dumps(payload, ensure_ascii=False)))


def _new(concept_id, term, source=None, origin="llm"):
    values = {"concept_id": concept_id, "canonical_term": term, "description": "후보 설명", "security_level": "C"}
    scope = {"scope": _scope("C", ["ALL_EMP"]) | {"status": None, "source_doc_id": source}} if origin == "llm" else {}
    return {"op": "create", "origin": origin, "values": values} | ({"source_doc_id": source} if source else {}) | scope


def _scope(level, depts):
    """출처 없는 승인 개념의 요청 때 열람 범위(후보의 `scope` 저장값 꼴)."""
    return {"status": "approved", "security_level": level, "allowed_depts": depts, "source_doc_id": None,
            "source_security_level": None, "source_allowed_depts": None}


SCOPE_B, SCOPE_C = _scope("B", ["HR"]), _scope("C", ["ALL_EMP"])  # 시드의 CON-T-B · CON-T-REL


async def _status(owner, task_id):
    return await owner.fetchval("SELECT status FROM review_task WHERE task_id = $1::uuid", task_id)


async def _task_audits(owner, task_id):
    return await owner.fetchval("SELECT count(*) FROM auth_audit_log WHERE detail_json->>'task_id' = $1", task_id)


async def _setup(db):
    await _seed(db.owner)
    await apply_increment(db.owner, "20261209_01_review_task_update_grant")


def test_llm_create_takes_the_current_source_acl_and_grade_a_source_is_hidden():
    async def run():
        async with isolated_db() as db:
            owner = db.owner
            await _setup(db)
            for doc_id in ("CAND-SRC", "CAND-SRC-A"):
                await _doc(owner, doc_id, "C", ["ALL_EMP"])
            t1 = await _task(owner, "ontology_candidate", candidate_key(" 후보용어 "), _new("CON-CAND-001", "후보용어", "CAND-SRC"))
            t2 = await _task(owner, "ontology_candidate", candidate_key("기밀후보"), _new("CON-CAND-002", "기밀후보", "CAND-SRC-A"))
            t3 = await _task(owner, "ontology_candidate", candidate_key("옛후보"), _new("CON-CAND-003", "옛후보", "ONT-GONE"))
            t4 = await _task(owner, "ontology_candidate", candidate_key("재무수동후보"), {
                "op": "create", "origin": "dept_manager", "requested_by": str(ADMIN_UID),
                "values": {"concept_id": "CON-CAND-FIN", "canonical_term": "재무수동후보", "description": "재무기밀",
                           "dept_owner": "FIN", "security_level": "B", "allowed_depts": ["FIN"]},
            })
            # 후보를 만든 뒤 출처가 C → B(FIN), 다른 출처는 A(HR)로 바뀜
            await owner.execute("UPDATE document SET security_level = 'B', allowed_depts = ARRAY['FIN'] WHERE doc_id = 'CAND-SRC'")
            await owner.execute("UPDATE document SET security_level = 'A', allowed_depts = ARRAY['HR'] WHERE doc_id = 'CAND-SRC-A'")
            async with role_pool(db, "rag_app") as pool, http(app := _make_app(pool)) as client:
                # COMMON · HR 소속 ADMIN 은 FIN 전용 B급 출처(CAND-SRC) · 출처 없는 B/FIN 새 개념 후보(t4)를 못 봄(12-31 사용자)
                assert not ({t1, t4} & {x["task_id"] for x in (await client.get(TASKS)).json()["candidates"]})
                assert not ({t1, t4} & {x["task_id"] for x in (await client.get(TASKS, headers=_as("admin_hr"))).json()["candidates"]})
                _err(await client.get(f"{TASKS}/{t1}", headers=_as("admin_hr")), 404, "NOT_FOUND")
                _err(await client.get(f"{TASKS}/{t4}", headers=_as("admin_hr")), 404, "NOT_FOUND")
                assert {t1, t2, t3, t4} <= {x["task_id"] for x in (await client.get(TASKS, headers=_as("chief"))).json()["candidates"]}
                # 회사가 ADMIN 에게 all 을 주면 HR ADMIN 도 다시 봄
                app.state.settings_snapshot = settings_snapshot(document_view_permissions=parse_setting(
                    "document_view_permissions", {"rules": [{"who": {"roles": ["ADMIN"]}, "allowed_depts": "all"}], "hide_answers_citing_levels": []}))
                assert {t1, t4} <= {x["task_id"] for x in (await client.get(TASKS, headers=_as("admin_hr"))).json()["candidates"]}
                del app.state.settings_snapshot

                listed = await client.get(TASKS, headers=_as("admin_fin"))
                assert listed.status_code == 200 and listed.headers["cache-control"] == "private, no-store", listed.text
                ids = [x["task_id"] for x in listed.json()["candidates"]]
                assert t1 in ids and t3 in ids and t2 not in ids  # A급 출처는 기본 ADMIN 목록에 없음
                assert t2 not in [x["task_id"] for x in (await client.get(TASKS, headers=_as("admin_hr"))).json()["candidates"]]
                assert t2 in [x["task_id"] for x in (await client.get(TASKS, headers=_as("chief"))).json()["candidates"]]
                assert [x["task_id"] for x in (await client.get(TASKS, params={"limit": 1}, headers=_as("admin_fin"))).json()["candidates"]] == [ids[0]]
                _err(await client.get(TASKS, params={"limit": 0}), 422, "VALIDATION_FAILED")
                detail = (await client.get(f"{TASKS}/{t1}", headers=_as("admin_fin"))).json()
                assert (detail["payload"]["op"], detail["status"], detail["created_at"][-6:]) == ("create", "pending", "+09:00")

                # 승인: 출처의 지금 등급 · 부서(후보에 적힌 C 가 아님), LLM 후보 = llm_approved, 감사에 task_id · origin
                ok = await client.post(f"{TASKS}/{t1}/approve", json={"note": "확인함"}, headers=_as("admin_fin"))
                assert ok.status_code == 200, ok.text
                body = ok.json()
                assert (body["status"], body["decided_by"], body["decision_note"]) == ("approved", str(ADMIN_UID), "확인함")
                c = body["concept"]
                assert (c["security_level"], c["allowed_depts"], c["source_type"], c["source_doc_id"]) == (
                    "B", ["FIN"], "llm_approved", "CAND-SRC")
                [audit] = await _audits(owner, "CON-CAND-001")
                assert (audit["op"], audit["task_id"], audit["origin"]) == ("create", t1, "llm")
                _err(await client.post(f"{TASKS}/{t1}/approve", headers=_as("admin_fin")), 409, "CONFLICT", "CANDIDATE_DECIDED")
                _err(await client.post(f"{TASKS}/{t1}/reject", json={"reason": "늦음"}, headers=_as("admin_fin")), 409, "CONFLICT", "CANDIDATE_DECIDED")

                # 출처가 A급: 못 보는 관리자 404, 보는 전사 관리자 409 — 둘 다 개념 · 결정 없음
                _err(await client.post(f"{TASKS}/{t2}/approve"), 404, "NOT_FOUND")
                _err(await client.get(f"{TASKS}/{t2}"), 404, "NOT_FOUND")
                _err(await client.post(f"{TASKS}/{t2}/approve", headers=_as("admin_hr")), 404, "NOT_FOUND")
                _err(await client.post(f"{TASKS}/{t2}/approve", headers=_as("chief")), 409, "CONFLICT", "SOURCE_UNAVAILABLE")
                _err(await client.post(f"{TASKS}/{t3}/approve"), 409, "CONFLICT", "SOURCE_UNAVAILABLE")  # 현행 판 없음
                assert (await _status(owner, t2), await _status(owner, t3)) == ("pending", "pending")
                assert not await owner.fetchval("SELECT count(*) FROM ontology_concept WHERE concept_id IN ('CON-CAND-002', 'CON-CAND-003')")

                # 반려: 사유 개인정보 두 단계, 결정 열에만(감사 없음)
                card = await client.post(f"{TASKS}/{t3}/reject", json={"reason": "카드 4111-1111-1111-1111"})
                _err(card, 400, "VALIDATION_FAILED")
                rej = await client.post(f"{TASKS}/{t3}/reject", json={"reason": "출처 없음 010-1234-5678"})
                assert rej.status_code == 200 and rej.json()["warnings"] == ["WARN:PII_IN_REASON"], rej.text
                assert rej.json()["status"] == "rejected" and "010-1234-5678" not in rej.json()["decision_note"]
                assert await _task_audits(owner, t3) == 0
                assert [x["task_id"] for x in (await client.get(TASKS, params={"status": "rejected"})).json()["candidates"]] == [t3]

                # 끈 기능(edit_dictionary 의 줄이 없음)과 역할 밖은 403
                _err(await client.get(TASKS, headers=_as("fin")), 403, "ROLE_REQUIRED")
                app.state.settings_snapshot = settings_snapshot(feature_permissions=without("edit_dictionary"))
                _err(await client.get(TASKS), 403, "ROLE_REQUIRED")
                _err(await client.post(f"{TASKS}/{t2}/reject", json={"reason": "x"}), 403, "ROLE_REQUIRED")

    asyncio.run(run())


def test_a_department_turned_off_does_not_stop_a_term_from_a_document_already_open_to_it():
    """새로 여는 것만 막음(서비스 기획서 v2.0 136줄): 이미 그 부서에 열린 문서에서 나온 용어는 승인되고, 출처 없이 그 부서를 적은 것은 그대로 막힘."""
    async def run():
        async with isolated_db() as db:
            owner = db.owner
            await _setup(db)
            await _doc(owner, "CAND-OFF", "B", ["FIN", "LGL"])
            drawn = _new("CON-OFF-001", "끈부서후보", "CAND-OFF")
            drawn["scope"] |= {"security_level": "B", "allowed_depts": ["FIN", "LGL"], "source_security_level": "B", "source_allowed_depts": ["FIN", "LGL"]}
            asked = _new("CON-OFF-002", "끈부서요청", origin="dept_manager")
            asked["values"] |= {"security_level": "B", "allowed_depts": ["LGL"]}
            t1, t2 = [await _task(owner, "ontology_candidate", name, payload) for name, payload in (("끈부서후보", drawn), ("끈부서요청", asked))]
            await owner.execute("UPDATE department SET is_active = FALSE WHERE dept_code = 'LGL'")
            async with role_pool(db, "rag_app") as pool, http(_make_app(pool)) as client:
                ok = await client.post(f"{TASKS}/{t1}/approve", headers=_as("chief"))
                assert ok.status_code == 200 and ok.json()["concept"]["allowed_depts"] == ["FIN", "LGL"], ok.text
                refused = await client.post(f"{TASKS}/{t2}/approve", headers=_as("chief"))
                assert (refused.status_code, refused.json()["error"]["field"]) == (422, "allowed_depts"), refused.text
                assert await _status(owner, t2) == "pending"
    asyncio.run(run())


def test_two_admins_approving_at_once_only_one_wins_and_stale_requests_are_409():
    async def run():
        async with isolated_db() as db:
            owner = db.owner
            await _setup(db)
            race = await _task(owner, "ontology_candidate", candidate_key("경합용어"),
                               _new("CON-CAND-RACE", "경합용어", origin="dept_manager"), target_type="concept_request")
            stale = await _task(owner, "dict_candidate", "CON-T-B", {
                "op": "update", "origin": "llm", "values": {"description": "새 설명"}, "before": {"description": "다른 값"},
                "scope": SCOPE_B})
            revoke = await _task(owner, "dict_candidate", "CON-T-REL", {
                "op": "revoke", "origin": "llm", "before": {"status": "approved"}, "scope": SCOPE_C}, reason="쓰지 않는 말")
            bad = await _task(owner, "dict_candidate", "CON-T-B", {"op": "update", "origin": "llm", "values": {"status": "x"},
                                                                   "before": {}}, target_type="concept_request")
            # scope 가 없거나 꼴이 틀린 저장값(빠진 항목 · 모르는 항목 · 부서가 글)은 승인하지 않음
            unscoped = [await _task(owner, "dict_candidate", f"CON-T-X{n}", {"op": "revoke", "origin": "llm",
                                                                            "before": {"status": "approved"}} | scope)
                        for n, scope in enumerate(({}, {"scope": None}, {"scope": {k: v for k, v in SCOPE_B.items() if k != "source_doc_id"}},
                                                   {"scope": SCOPE_B | {"extra": 1}}, {"scope": SCOPE_C | {"allowed_depts": "ALL_EMP"}}))]
            async with role_pool(db, "rag_app") as pool, http(_make_app(pool)) as client:
                # 첫 요청이 작업 행을 쥐고 사전 잠금에서 기다리는 동안 둘째는 작업 행에서 기다림 → 하나만 200, 나머지 409
                async with owner.transaction():
                    await lock_dictionary(owner, shared=False)
                    tasks = [asyncio.create_task(client.post(f"{TASKS}/{race}/approve")) for _ in range(2)]
                    for _ in range(100):
                        if await owner.fetchval(WAITERS) == 1:
                            break
                        await asyncio.sleep(0.05)
                    await asyncio.sleep(0.3)
                results = await asyncio.gather(*tasks)
                assert sorted(r.status_code for r in results) == [200, 409]
                assert next(r for r in results if r.status_code == 409).json()["error"]["detail"]["reason"] == "CANDIDATE_DECIDED"
                won = next(r for r in results if r.status_code == 200).json()["concept"]
                assert (won["source_type"], won["security_level"]) == ("manual", "C")  # 사람 요청 = manual, 요청 값
                assert [(a["task_id"], a["origin"]) for a in await _audits(owner, "CON-CAND-RACE")] == [(race, "dept_manager")]

                # 요청 때 값(before)과 지금 값이 다르면 409, 아무것도 안 바뀜 (CON-T-B 는 HR B급 → admin_hr)
                _err(await client.post(f"{TASKS}/{stale}/approve", headers=_as("admin_hr")), 409, "CONFLICT", "CONCEPT_CHANGED")
                assert await _status(owner, stale) == "pending" and await _audits(owner, "CON-T-B") == []
                for t in (bad, *unscoped):
                    _err(await client.post(f"{TASKS}/{t}/approve", headers=_as("admin_hr")), 409, "CONFLICT", "CANDIDATE_INVALID")

                # 회수 후보: status 권한만으로 승인, 감사 reason 은 작업 행 사유
                ok = await client.post(f"{TASKS}/{revoke}/approve")
                assert ok.status_code == 200 and ok.json()["concept"]["status"] == "revoked", ok.text
                last = (await _audits(owner, "CON-T-REL"))[-1]
                assert (last["op"], last["task_id"], last["reason"]) == ("revoke", revoke, "쓰지 않는 말")

    asyncio.run(run())


def test_update_approval_is_503_without_the_content_privilege_and_200_with_it():
    async def run():
        async with isolated_db() as db:
            owner = db.owner
            await _setup(db)
            task = await _task(owner, "dict_candidate", "CON-T-B", {
                "op": "update", "origin": "llm", "values": {"synonyms": ["새말"]}, "before": {"synonyms": []}, "scope": SCOPE_B})
            async with role_pool(db, "rag_app") as pool, http(_make_app(pool)) as client:
                hr = _as("admin_hr")
                r = await client.post(f"{TASKS}/{task}/approve", headers=hr)
                assert "용어 사전 수정 권한" in _err(r, 503, "SERVICE_UNAVAILABLE")["message"]
                assert await _status(owner, task) == "pending" and await _audits(owner, "CON-T-B") == []
                assert await owner.fetchval("SELECT synonyms FROM ontology_concept WHERE concept_id = 'CON-T-B'") == []

                await apply_increment(owner, CONTENT_INCREMENT)
                ok = await client.post(f"{TASKS}/{task}/approve", headers=hr)
                assert ok.status_code == 200 and ok.json()["concept"]["synonyms"] == ["새말"], ok.text
                [audit] = await _audits(owner, "CON-T-B")
                assert (audit["op"], audit["after"], audit["task_id"], audit["origin"]) == ("update", {"synonyms": ["새말"]}, task, "llm")
                assert await _status(owner, task) == "approved"

    asyncio.run(run())


def test_hidden_doc_ids_never_reach_the_admin_and_bad_shapes_are_not_approved():
    """검토 재현 [5] · [11] · [12] · 2.1 쪽 [6] · [7]: 소속 밖 A급 문서 ID 는 목록 · 상세 · 결정 응답 어디에도 없음(보는 관리자는 봄),
    작업 종류 · op 짝이 어긋난 행 · 빈 before · 표기 · 동의어 · 설명 밖 수정 값은 승인하지 않음."""
    async def run():
        async with isolated_db() as db:
            owner = db.owner
            await _setup(db)
            await apply_increment(owner, CONTENT_INCREMENT)
            new = _new("CON-CAND-REL", "관련후보")
            new["values"]["related_doc_ids"] = ["ONT-A-HR", "ONT-C-001"]
            t_new = await _task(owner, "ontology_candidate", candidate_key("관련후보"), new)
            t_upd = await _task(owner, "dict_candidate", "CON-T-REL", {
                "op": "update", "origin": "llm", "values": {"description": "새 설명"},
                "before": {"description": "설명", "related_doc_ids": ["ONT-A-HR", "ONT-C-001"]}, "scope": SCOPE_C})
            t_mis = await _task(owner, "ontology_candidate", "CON-T-SRCA", {
                "op": "update", "origin": "llm", "values": {"description": "x"}, "before": {"description": "설명"}})
            t_empty = await _task(owner, "dict_candidate", "CON-T-B", {
                "op": "update", "origin": "llm", "values": {"description": "x"}, "before": {}})
            t_rel = await _task(owner, "dict_candidate", "CON-T-B", {
                "op": "update", "origin": "dept_manager", "values": {"related_doc_ids": ["ONT-C-001"]}, "before": {"related_doc_ids": []}},
                target_type="concept_request")
            async with role_pool(db, "rag_app") as pool, http(_make_app(pool)) as client:
                listed = await client.get(TASKS)
                ids = [x["task_id"] for x in listed.json()["candidates"]]
                assert t_new in ids and t_upd in ids and t_mis not in ids, listed.text  # 어긋난 행도 개념 출처 숨김에 걸림
                details = [await client.get(f"{TASKS}/{t}") for t in (t_new, t_upd)]
                for text in (listed.text, *(d.text for d in details)):
                    assert "ONT-A-HR" not in text
                assert details[0].json()["payload"]["values"]["related_doc_ids"] == ["ONT-C-001"]
                hr = await client.get(f"{TASKS}/{t_upd}", headers=_as("admin_hr"))
                assert hr.json()["payload"]["before"]["related_doc_ids"] == ["ONT-C-001"]
                chief = await client.get(f"{TASKS}/{t_upd}", headers=_as("chief"))
                assert chief.json()["payload"]["before"]["related_doc_ids"] == ["ONT-A-HR", "ONT-C-001"]

                # 승인은 저장값(before 의 숨긴 ID 포함)으로 낡은 요청을 보고, 응답에도 숨긴 ID 없음
                ok = await client.post(f"{TASKS}/{t_upd}/approve")
                assert ok.status_code == 200 and "ONT-A-HR" not in ok.text, ok.text
                assert await owner.fetchval("SELECT related_doc_ids FROM ontology_concept WHERE concept_id = 'CON-T-REL'") == [
                    "ONT-A-HR", "ONT-C-001"]

                _err(await client.post(f"{TASKS}/{t_mis}/approve"), 404, "NOT_FOUND")
                _err(await client.post(f"{TASKS}/{t_mis}/approve", headers=_as("admin_hr")), 404, "NOT_FOUND")
                _err(await client.post(f"{TASKS}/{t_mis}/approve", headers=_as("chief")), 409, "CONFLICT", "CANDIDATE_INVALID")
                for t in (t_empty, t_rel):
                    _err(await client.post(f"{TASKS}/{t}/approve", headers=_as("chief")), 409, "CONFLICT", "CANDIDATE_INVALID")
                assert await _audits(owner, "CON-T-B") == []

    asyncio.run(run())


async def _walk(client, limit, actor="admin"):
    """사전 후보 목록(pending)을 next_cursor 로 끝까지: 쪽마다 task_id 목록."""
    pages, cursor = [], None
    while True:
        res = await client.get(TASKS, params={"limit": limit} | ({"cursor": cursor} if cursor else {}), headers=_as(actor))
        assert res.status_code == 200, res.text
        pages.append([x["task_id"] for x in res.json()["candidates"]])
        if (cursor := res.json()["next_cursor"]) is None:
            return pages


PENDING_SQL = "SELECT task_id::text FROM review_task WHERE status = 'pending' AND NOT task_id = ANY($1::uuid[]) ORDER BY created_at, task_id"


def test_cursor_pages_skip_nothing_when_candidates_are_decided_tied_or_hidden():
    """검토 P2-1 재현: 부서 관리자 요청 6건, 첫 쪽 3건 반려 뒤 다음 쪽 = 남은 3건(OFFSET 이면 빈 쪽). 한 트랜잭션(같은 시각) 후보를
    끝까지 넘겨 빠짐 · 겹침 0, 사이의 숨긴 후보(소속 밖 A급 출처)는 limit 에 세지 않음, 다음 쪽이 없으면(딱 limit 건 포함) null."""
    async def run():
        async with isolated_db() as db:
            owner = db.owner
            await _setup(db)
            async with role_pool(db, "rag_app") as pool, http(_make_app(pool)) as client:
                for n in range(6):
                    body = {"op": "create", "reason": "부서 용어",
                            "values": {"concept_id": f"CON-PAGE-{n}", "canonical_term": f"쪽용어{n}", "description": "설명"}}
                    made = await client.post("/admin/v1/ontology/requests", json=body, headers=_as("fin"))
                    assert made.status_code == 201, made.text
                first = (await client.get(TASKS, params={"limit": 3})).json()
                decided = [x["task_id"] for x in first["candidates"]]
                assert len(decided) == 3 and first["next_cursor"], first
                for t in decided:
                    assert (await client.post(f"{TASKS}/{t}/reject", json={"reason": "중복"})).status_code == 200
                second = (await client.get(TASKS, params={"limit": 3, "cursor": first["next_cursor"]})).json()
                rest = [r[0] for r in await owner.fetch(PENDING_SQL, [])]
                assert len(rest) == 3 and [x["task_id"] for x in second["candidates"]] == rest, second
                assert second["next_cursor"] is None  # 딱 limit 건이고 뒤가 없음
                stale = await client.get(TASKS, params={"status": "rejected", "cursor": first["next_cursor"]})
                _err(stale, 422, "VALIDATION_FAILED")  # 다른 status 의 커서

                async with owner.transaction():  # 같은 now(): 순서는 task_id 로만, 숨긴 후보가 사이사이에 섞임
                    for n in range(7):
                        await _task(owner, "ontology_candidate", candidate_key(f"같은때{n}"), _new(f"CON-TIE-{n}", f"같은때{n}"))
                    hidden = [await _task(owner, "ontology_candidate", candidate_key(f"숨은{n}"), _new(f"CON-HID-{n}", f"숨은{n}", "ONT-A-HR"))
                              for n in range(5)]
                assert await owner.fetchval("SELECT count(DISTINCT created_at) FROM review_task WHERE target_id LIKE '같은때%'") == 1
                visible, everything = [r[0] for r in await owner.fetch(PENDING_SQL, hidden)], [r[0] for r in await owner.fetch(PENDING_SQL, [])]
                assert len(visible) == 10 and len(everything) == 15
                for limit, sizes in ((2, [2] * 5), (3, [3, 3, 3, 1]), (10, [10]), (11, [10])):
                    pages = await _walk(client, limit)
                    assert [len(p) for p in pages] == sizes and sum(pages, []) == visible, (limit, pages)
                assert sum(await _walk(client, 4, "admin_hr"), []) == visible  # 기본 HR ADMIN 도 A급 출처 후보는 숨김
                assert sum(await _walk(client, 4, "chief"), []) == everything  # 출처를 보는 전사 관리자는 숨긴 후보도

    asyncio.run(run())


def test_candidate_payload_shows_only_defined_fields_of_the_right_shape():
    """검토 P3-1: 정의 밖 꼴(관련 문서가 글 · values 가 객체 배열 · 맨 위 키 · 출처가 객체 · 배열 · 설명이 목록)의 숨긴 A급 문서 ID 는
    HR 아닌 관리자의 목록 · 상세 · 반려 응답에 없음(그 키를 뺌), 승인은 저장값으로 판정(409 CANDIDATE_INVALID). 정상 후보(추가 · 수정 ·
    회수)의 내용은 저장값 그대로(키 순서 포함), 요청 때 열람 범위(scope)만 어느 응답에도 없음."""
    async def run():
        async with isolated_db() as db:
            owner = db.owner
            await _setup(db)
            base = _new("CON-SHAPE", "꼴후보")
            values = base["values"]
            bad = {
                "text": (base | {"values": values | {"related_doc_ids": "ONT-A-HR"}}, base),
                "array": (base | {"values": [values | {"related_doc_ids": ["ONT-A-HR"]}]}, {"op": "create", "origin": "llm"}),
                "top": (base | {"related_doc_ids": ["ONT-A-HR"]}, base),
                "src_obj": (base | {"source_doc_id": {"doc_id": "ONT-A-HR"}}, base),
                "src_arr": (base | {"source_doc_id": ["ONT-A-HR"]}, base),
                "desc_list": (base | {"values": values | {"description": ["ONT-A-HR"]}},
                              base | {"values": {k: v for k, v in values.items() if k != "description"}}),
            }
            bad_ids = {name: await _task(owner, "ontology_candidate", candidate_key(f"꼴{name}"), stored)
                       for name, (stored, _) in bad.items()}
            normal = {
                "create": ("ontology_candidate", candidate_key("정상추가"), {
                    "op": "create", "origin": "llm", "source_doc_id": "ONT-C-001", "scope": base["scope"], "values": {
                        "concept_id": "CON-SHAPE-OK", "canonical_term": "정상추가", "synonyms": ["정상"], "description": "설명",
                        "term_type": "jargon", "dept_owner": "COMMON", "related_doc_ids": ["ONT-C-001"], "knowledge_pack": "base",
                        "security_level": "C", "allowed_depts": ["ALL_EMP"]}}),
                "update": ("dict_candidate", "CON-T-REL", {
                    "op": "update", "origin": "dept_manager", "requested_by": str(ADMIN_UID),
                    "values": {"description": "새 설명", "synonyms": ["새말"]}, "before": {"description": "설명", "synonyms": ["관련동의어"]},
                    "scope": SCOPE_C}),
                "revoke": ("dict_candidate", "CON-T-B", {"op": "revoke", "origin": "llm", "before": {"status": "approved"},
                                                          "scope": SCOPE_B}),
            }
            normal_ids = {name: await _task(owner, task_type, target, stored) for name, (task_type, target, stored) in normal.items()}
            stored = dict(await owner.fetch("SELECT task_id::text, payload_json::text FROM review_task"))
            async with role_pool(db, "rag_app") as pool, http(_make_app(pool)) as client:
                listed = await client.get(TASKS, params={"limit": 50})
                assert listed.status_code == 200 and "ONT-A-HR" not in listed.text, listed.text
                shown = {x["task_id"]: x["payload"] for x in listed.json()["candidates"]}
                for name, t in bad_ids.items():
                    detail = await client.get(f"{TASKS}/{t}")
                    assert detail.status_code == 200 and "ONT-A-HR" not in detail.text, detail.text
                    assert detail.json()["payload"] == shown[t] == {k: v for k, v in bad[name][1].items() if k != "scope"}, name
                    if name != "top":  # 맨 위 키는 CandidatePayload 가 무시해 승인 가능(정의 밖 키, 응답에서만 뺌)
                        _err(await client.post(f"{TASKS}/{t}/approve"), 409, "CONFLICT", "CANDIDATE_INVALID")
                    rej = await client.post(f"{TASKS}/{t}/reject", json={"reason": "형식 오류"})
                    assert rej.status_code == 200 and rej.json()["status"] == "rejected" and "ONT-A-HR" not in rej.text, rej.text
                listed_hr = await client.get(TASKS, params={"limit": 50}, headers=_as("admin_hr"))
                shown_hr = {x["task_id"]: x["payload"] for x in listed_hr.json()["candidates"]}
                for name, t in normal_ids.items():  # 요청 때 열람 범위(scope)만 빠짐 (revoke 대상 CON-T-B 는 HR B급 → admin_hr)
                    if name == "revoke":
                        assert t not in shown
                        detail = (await client.get(f"{TASKS}/{t}", headers=_as("admin_hr"))).json()["payload"]
                        list_item = shown_hr[t]
                    else:
                        detail = (await client.get(f"{TASKS}/{t}")).json()["payload"]
                        list_item = shown[t]
                    kept = {k: v for k, v in json.loads(stored[t]).items() if k != "scope"}
                    assert json.dumps(detail) == json.dumps(list_item) == json.dumps(kept) and "scope" not in listed.text, name

    asyncio.run(run())


def test_candidate_scope_checks_historical_source_doc_type():
    """검토 6 P2: 사규 출처일 때 기록한 후보는 출처가 OJT 로 개정돼도 OJT 전용 보기 관리자에게 숨기고,
    당시 종류가 없는 기존 후보의 옛 값(before)은 종류 제한 관리자에게 가림."""
    async def run():
        async with isolated_db() as db:
            owner = db.owner
            await _setup(db)
            await _doc(owner, "CAND-DT", "B", ["HR"])
            await owner.execute(
                "INSERT INTO ontology_concept (concept_id, canonical_term, synonyms, description, dept_owner, related_doc_ids,"
                " security_level, allowed_depts, source_type, source_doc_id, is_active)"
                " VALUES ('CON-T-DT', '종류시험어', '{}', '원래 설명', 'HR', '{}', 'B', ARRAY['HR'], 'manual', 'CAND-DT', TRUE)"
            )
            scope_with_type = {
                "status": "approved", "security_level": "B", "allowed_depts": ["HR"],
                "source_doc_id": "CAND-DT", "source_security_level": "B", "source_allowed_depts": ["HR"],
                "source_doc_type": "official_policy",
            }
            scope_legacy = {k: v for k, v in scope_with_type.items() if k != "source_doc_type"}
            t_typed = await _task(owner, "dict_candidate", "CON-T-DT", {
                "op": "update", "origin": "llm", "values": {"description": "새 설명"},
                "before": {"description": "사규 옛 설명"}, "scope": scope_with_type,
            })
            t_legacy = await _task(owner, "dict_candidate", "CON-T-DT", {
                "op": "update", "origin": "llm", "values": {"description": "새 설명2"},
                "before": {"description": "종류 미상 옛 설명"}, "scope": scope_legacy,
            }, target_type="concept_request", reason="사규 옛 사유 인용")
            await owner.execute("UPDATE review_task SET decision_note = '사규 옛 결정 메모' WHERE task_id = $1::uuid", t_legacy)
            # 출처 문서가 사규 → OJT 로 개정
            await owner.execute("UPDATE document SET doc_type = 'ojt_guide' WHERE doc_id = 'CAND-DT'")

            async with role_pool(db, "rag_app") as pool, http(app := _make_app(pool)) as client:
                app.state.settings_snapshot = settings_snapshot(document_view_permissions=parse_setting(
                    "document_view_permissions", {
                        "rules": [{"who": {"roles": ["ADMIN"]}, "allowed_depts": ["own_dept"], "doc_types": ["ojt_guide"]}],
                        "hide_answers_citing_levels": [],
                    },
                ))
                listed = await client.get(TASKS, headers=_as("admin_hr"))
                assert listed.status_code == 200, listed.text
                ids = {x["task_id"] for x in listed.json()["candidates"]}
                assert t_typed not in ids and t_legacy in ids
                for secret in ("사규 옛 설명", "종류 미상 옛 설명", "사규 옛 사유 인용", "사규 옛 결정 메모"):
                    assert secret not in listed.text
                _err(await client.get(f"{TASKS}/{t_typed}", headers=_as("admin_hr")), 404, "NOT_FOUND")
                det_legacy = await client.get(f"{TASKS}/{t_legacy}", headers=_as("admin_hr"))
                assert det_legacy.status_code == 200 and "before" not in det_legacy.json()["payload"]
                assert (det_legacy.json()["reason"], det_legacy.json()["decision_note"]) == (None, None)

                # 전사 관리자는 둘 다와 before · reason · decision_note 를 모두 봄
                det_chief = await client.get(f"{TASKS}/{t_typed}", headers=_as("chief"))
                assert det_chief.status_code == 200 and det_chief.json()["payload"]["before"]["description"] == "사규 옛 설명"
                det_chief_leg = await client.get(f"{TASKS}/{t_legacy}", headers=_as("chief"))
                assert det_chief_leg.status_code == 200 and det_chief_leg.json()["payload"]["before"]["description"] == "종류 미상 옛 설명"
                assert (det_chief_leg.json()["reason"], det_chief_leg.json()["decision_note"]) == ("사규 옛 사유 인용", "사규 옛 결정 메모")

                # 검토 7 P2: 출처가 그대로인 옛 수정 후보는 승인 가능(200), 범위가 바뀐 옛 후보는 409 CONCEPT_CHANGED
                await apply_increment(owner, CONTENT_INCREMENT)
                await owner.execute("UPDATE review_task SET status = 'rejected' WHERE task_id = $1::uuid", t_legacy)
                t_legacy_ok = await _task(owner, "dict_candidate", "CON-T-DT", {
                    "op": "update", "origin": "llm", "values": {"description": "옛 후보 승인"},
                    "before": {"description": "원래 설명"}, "scope": scope_legacy,
                }, target_type="concept_request")
                ok = await client.post(f"{TASKS}/{t_legacy_ok}/approve", headers=_as("chief"))
                assert ok.status_code == 200 and ok.json()["concept"]["description"] == "옛 후보 승인", ok.text
                t_legacy_chg = await _task(owner, "dict_candidate", "CON-T-DT", {
                    "op": "update", "origin": "llm", "values": {"description": "범위 다름"},
                    "before": {"description": "옛 후보 승인"}, "scope": scope_legacy | {"source_security_level": "C"},
                }, target_type="concept_request")
                _err(await client.post(f"{TASKS}/{t_legacy_chg}/approve", headers=_as("chief")), 409, "CONFLICT", "CONCEPT_CHANGED")

    asyncio.run(run())
