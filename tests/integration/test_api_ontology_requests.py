"""부서 관리자의 사전 변경 요청 3경로 실제 `rag_app` 통합 시험(정책 설정화 계획 2.2 "시험").

제출 → 사전 후보 검수(2.1) 목록 → 승인 → `dict_update`(origin = dept_manager), 같은 대상 대기 하나, 끄면 404 · 대기 요청은
2.1 에서 처리, 역할 밖 403, 다른 부서 B 거부, 개인정보 400. 2.2 를 빼면 이 파일도 지운다.
"""
import asyncio
import json

import asyncpg
from fakes import settings_snapshot
import pytest
from integration_common import MIGRATIONS, apply_increment
from test_api_ontology_admin import ADMIN_UID, CONCEPTS, CONTENT_INCREMENT, CONTEXTS, _as, _audits, _ctx, _err, _make_app, _seed
from test_api_ontology_candidates import _doc, _status
from test_api_rate_limits import http, isolated_db, role_pool

from rag_shared.policy_settings import parse_setting

REQUESTS = "/admin/v1/ontology/requests"
TASKS = "/admin/v1/ontology/candidates"
FIN = _as("fin")
AUDIT_COUNT = "SELECT count(*) FROM auth_audit_log"
SNAPSHOT = ("(SELECT md5(string_agg(c::text, ',' ORDER BY c.concept_id)) FROM ontology_concept c)"
            " || (SELECT count(*) FROM review_task)::text")
ADD_CONCEPT = ("INSERT INTO ontology_concept (concept_id, canonical_term, synonyms, description, dept_owner, related_doc_ids,"
               " security_level, allowed_depts, source_type, source_doc_id, is_active)"
               " VALUES ($1, $2, '{}', '원래 설명', 'COMMON', '{}', $3, $4, 'manual', $5, TRUE)")
SET_DOC = "UPDATE document SET security_level = $2, allowed_depts = $3 WHERE doc_id = $1"
SET_CONCEPT = "UPDATE ontology_concept SET security_level = $2, allowed_depts = $3 WHERE concept_id = $1"
CONCEPT_ROW = "SELECT c::text FROM ontology_concept c WHERE concept_id = $1"
LOCK_WAITS = "SELECT count(*) FROM pg_locks WHERE NOT granted"
# 요청 뒤 열람 범위가 바뀌는 경우: (이름, 개념 등급 · 부서, 출처 문서 있음, 요청 뒤 바꾸는 순서 [(문서 · 개념, 등급, 부서)], 승인 관리자, 상태)
CHANGES = [
    ("c_to_other_b", "C", ["ALL_EMP"], False, [("concept", "B", ["HR"])], "chief", 409),  # (ㄱ)
    ("own_b_to_other_b", "B", ["FIN"], False, [("concept", "B", ["HR"])], "chief", 409),  # (ㄴ)
    ("depts_widen", "B", ["FIN"], False, [("concept", "B", ["FIN", "HR"])], "admin_fin", 409),  # (ㄷ)
    ("source_to_a", "C", ["ALL_EMP"], True, [("doc", "A", ["HR"])], "chief", 409),  # (ㄹ) 개념 등급은 그대로, 꺼지기만 함
    ("back_again", "C", ["ALL_EMP"], True, [("doc", "B", ["HR"]), ("doc", "C", ["ALL_EMP"])], "admin", 200),
    ("order_only", "B", ["FIN", "HR"], False, [("concept", "B", ["HR", "FIN"])], "admin_fin", 200),
]


def _create(concept_id, term, **values):
    return {"op": "create", "reason": "부서 업무 용어", "values": {"concept_id": concept_id, "canonical_term": term,
                                                               "description": "재무 설명"} | values}


def _snapshot(change_requests):
    return settings_snapshot(ontology_policy=parse_setting("ontology_policy", {"change_requests": change_requests}))


def test_submit_shows_in_the_candidate_queue_and_approval_records_dept_manager_origin():
    async def run():
        async with isolated_db() as db:
            owner = db.owner
            await _seed(owner)
            await apply_increment(owner, "20261209_01_review_task_update_grant")
            async with role_pool(db, "rag_app") as pool, http(app := _make_app(pool)) as client:
                audits = await owner.fetchval(AUDIT_COUNT)
                made = await client.post(REQUESTS, json=_create("CON-REQ-001", " 재무요청어 "), headers=FIN)
                assert made.status_code == 201 and made.headers["cache-control"] == "private, no-store", made.text
                req = made.json()
                assert (req["task_type"], req["target_type"], req["target_id"], req["target_dept_owner"]) == (
                    "ontology_candidate", "concept_request", "재무요청어", "FIN")
                assert (req["payload"]["origin"], req["payload"]["requested_by"], req["status"]) == ("dept_manager", str(ADMIN_UID),
                                                                                                    "pending")
                assert await owner.fetchval(AUDIT_COUNT) == audits  # 제출은 사전을 바꾸지 않아 감사 없음

                # 같은 대상(정규화 표기) 대기 하나: 409. 2.1 목록에 보이고 승인하면 manual · origin dept_manager
                _err(await client.post(REQUESTS, json=_create("CON-REQ-002", "재무요청어"), headers=FIN), 409, "CONFLICT", "REQUEST_PENDING")
                assert req["task_id"] in [x["task_id"] for x in (await client.get(TASKS)).json()["candidates"]]
                ok = await client.post(f"{TASKS}/{req['task_id']}/approve")
                assert ok.status_code == 200 and ok.json()["concept"]["source_type"] == "manual", ok.text
                [audit] = await _audits(owner, "CON-REQ-001")
                assert (audit["op"], audit["origin"], audit["task_id"]) == ("create", "dept_manager", req["task_id"])
                mine = (await client.get(f"{REQUESTS}/mine", headers=FIN)).json()["requests"]
                assert [(x["task_id"], x["status"]) for x in mine] == [(req["task_id"], "approved")]

                # 고칠 개념: C · D 와 자기 부서 B 만(HR 의 B 개념 CON-T-B 없음). 다른 부서 B 수정 · 회수 요청 404, B 추가는 자기 부서만
                ids = [x["concept_id"] for x in (await client.get(f"{REQUESTS}/concepts", headers=FIN)).json()["concepts"]]
                assert "CON-REQ-001" in ids and "CON-T-REL" in ids and "CON-T-B" not in ids
                for body in ({"op": "revoke", "concept_id": "CON-T-B", "reason": "r"},
                             {"op": "update", "concept_id": "CON-T-B", "values": {"description": "x"}, "reason": "r"}):
                    _err(await client.post(REQUESTS, json=body, headers=FIN), 404, "NOT_FOUND")
                other = _create("CON-REQ-B", "인사비급", security_level="B", allowed_depts=["HR"])
                assert _err(await client.post(REQUESTS, json=other, headers=FIN), 422, "VALIDATION_FAILED")["field"] == "allowed_depts"
                own = await client.post(REQUESTS, json=_create("CON-REQ-B", "재무비급", security_level="B", allowed_depts=["FIN"]),
                                        headers=FIN)
                assert own.status_code == 201, own.text

                # 개인정보: 사유 · 설명 치명 400, 연락처는 가려 저장 + 경고
                card = "카드 4111-1111-1111-1111"
                assert _err(await client.post(REQUESTS, json=_create("CON-REQ-3", "a") | {"reason": card}, headers=FIN),
                            400, "VALIDATION_FAILED")["field"] == "reason"
                assert _err(await client.post(REQUESTS, json=_create("CON-REQ-3", "a", description=card), headers=FIN),
                            400, "VALIDATION_FAILED")["field"] == "description"
                warn = await client.post(REQUESTS, json={"op": "revoke", "concept_id": "CON-T-REL", "reason": "담당 010-1234-5678"},
                                         headers=FIN)
                assert warn.status_code == 201 and warn.json()["warnings"] == ["WARN:PII_IN_REASON"], warn.text
                assert "010-1234-5678" not in warn.json()["reason"]
                assert warn.json()["payload"]["before"] == {"status": "approved"}

                # 역할 밖 403(기본 [DEPT_MANAGER] — ADMIN · 직원 모두 밖), 설정으로 역할을 바꾸면 따라감
                for actor in ("emp", "admin"):
                    _err(await client.get(f"{REQUESTS}/mine", headers=_as(actor)), 403, "ROLE_REQUIRED")
                app.state.settings_snapshot = _snapshot({"roles": ["EMPLOYEE"]})
                assert (await client.get(f"{REQUESTS}/mine", headers=_as("emp"))).status_code == 200
                _err(await client.get(f"{REQUESTS}/mine", headers=FIN), 403, "ROLE_REQUIRED")

                # 끄면 세 경로 404(인증 · 본문 검사보다 먼저), 이미 들어온 대기 요청은 2.1 에서 승인 · 반려
                app.state.settings_snapshot = _snapshot({"enabled": False})
                for method, url, body in (("POST", REQUESTS, {}), ("GET", f"{REQUESTS}/mine", None),
                                          ("GET", f"{REQUESTS}/concepts", None)):
                    _err(await client.request(method, url, json=body, headers=FIN), 404, "NOT_FOUND")
                _err(await client.get(f"{REQUESTS}/mine", headers=_as("anon")), 404, "NOT_FOUND")
                _err(await client.post(f"{TASKS}/{own.json()['task_id']}/approve"), 404, "NOT_FOUND")
                assert (await client.post(f"{TASKS}/{own.json()['task_id']}/approve", headers=_as("admin_fin"))).status_code == 200
                rej = await client.post(f"{TASKS}/{warn.json()['task_id']}/reject", json={"reason": "아직 씀"})
                assert rej.status_code == 200 and rej.json()["status"] == "rejected", rej.text

    asyncio.run(run())


async def _rewrite_keys(conn):
    """따로 둔 SQL(증분 07 의 자료 고침)을 표의 소유자로 돌림."""
    role = await conn.fetchval("SELECT relowner::regrole::text FROM pg_class WHERE oid = 'public.review_task'::regclass")
    async with conn.transaction():
        await conn.execute(f"SET LOCAL ROLE {role}")
        await conn.execute((MIGRATIONS.parents[1] / "proposals" / "v2.4" / "feature-permissions.data.sql").read_text(encoding="utf-8"))


def test_a_request_rejected_while_the_correction_waits_keeps_its_key():
    """따로 둔 SQL 은 대기 중인 요청의 열쇠만 바꿈: 검수가 쥔 줄을 기다리는 사이 반려되면 그대로 두고, 나머지 대기 줄은 바꿈."""
    async def run():
        async with isolated_db() as db:
            owner = db.owner
            await _seed(owner)
            for term in ("반려될말", "남을말"):
                await owner.execute("INSERT INTO review_task (task_type, target_type, target_id, payload_json) VALUES ('ontology_candidate', 'concept_request', $1, $2::jsonb)", term,
                                    json.dumps(_create("CON-WAIT", term, security_level="B", allowed_depts=["HR"]) | {"origin": "dept_manager"}, ensure_ascii=False))
            other = await asyncpg.connect(db.dsn("postgres"))
            try:
                async with owner.transaction():
                    await owner.execute("UPDATE review_task SET status = 'rejected' WHERE target_id = '반려될말'")
                    waiting = asyncio.create_task(_rewrite_keys(other))
                    for _ in range(100):
                        if waiting.done() or await owner.fetchval(LOCK_WAITS) == 1:
                            break
                        await asyncio.sleep(0.05)
                    assert await owner.fetchval(LOCK_WAITS) == 1 and not waiting.done()
                await asyncio.wait_for(waiting, 10)
            finally:
                await other.close()
            assert {tuple(row) for row in await owner.fetch("SELECT target_id, status FROM review_task")} == {("반려될말", "rejected"), ("HR 남을말", "pending")}

    asyncio.run(run())


def test_departments_ask_for_the_same_grade_b_term_without_seeing_each_other():
    """부서가 다르면 같은 표기를 따로 둘 수 있음(18차 회신 47 · 48줄): 다른 부서의 대기 요청이 막지도 드러나지도 않음. 같은 부서는 하나.
    전에 저장된 대기 줄(열쇠에 부서 없음)은 따로 둔 SQL 이 새 열쇠로 바꿔, 같은 부서의 같은 요청이 두 줄 열리지 않음."""
    def grade_b(concept_id, dept):
        return _create(concept_id, "희망 퇴직", security_level="B", allowed_depts=[dept])

    async def run():
        async with isolated_db() as db:
            owner = db.owner
            await _seed(owner)
            async with role_pool(db, "rag_app") as pool, http(_make_app(pool)) as client:
                hr = _as("hr")
                first = await client.post(REQUESTS, json=grade_b("CON-SAME-HR", "HR"), headers=hr)
                assert first.status_code == 201 and first.json()["target_id"] == "HR 희망퇴직", first.text
                other = await client.post(REQUESTS, json=grade_b("CON-SAME-FIN", "FIN"), headers=FIN)
                assert other.status_code == 201 and other.json()["target_id"] == "FIN 희망퇴직", other.text
                assert (await client.post(REQUESTS, json=_create("CON-SAME-ALL", "희망퇴직"), headers=FIN)).status_code == 201  # 등급이 달라도 따로
                _err(await client.post(REQUESTS, json=grade_b("CON-SAME-HR2", "HR"), headers=hr), 409, "CONFLICT", "REQUEST_PENDING")

                await owner.execute("DELETE FROM review_task WHERE target_id NOT LIKE 'HR %'")
                await owner.execute("UPDATE review_task SET target_id = '희망퇴직'")  # 앞 릴리스가 쓴 줄
                for _ in range(2):
                    await _rewrite_keys(owner)
                assert await owner.fetchval("SELECT string_agg(target_id, ',') FROM review_task") == "HR 희망퇴직"
                _err(await client.post(REQUESTS, json=grade_b("CON-SAME-HR2", "HR"), headers=hr), 409, "CONFLICT", "REQUEST_PENDING")
                assert (await client.post(REQUESTS, json=grade_b("CON-SAME-FIN", "FIN"), headers=FIN)).status_code == 201

    asyncio.run(run())


def test_no_doc_ids_leak_and_requests_stay_in_contract_and_own_dept():
    """검토 재현 [1] · [3] · [5]: 다른 부서 B급 · 소속 밖 A급 문서 ID 가 2.2 · 2.1 응답 어디에도 없음. [6] · [7]: 수정 요청은
    표기 · 동의어 · 설명만(관련 문서 · 열람 값 · 소관 · 팩 422). [8] 빈 수정 · C 인데 부서 열람 값은 제출 때 422, [9] 안쪽 공백만
    다른 표기는 같은 대기, P3-6 새 개념 소관은 요청자 부서(본문 dept_owner 422)."""
    async def run():
        async with isolated_db() as db:
            owner = db.owner
            await _seed(owner)
            await owner.execute("INSERT INTO document (doc_id, title, doc_type, knowledge_pack, dept_owner, security_level, allowed_depts)"
                                " VALUES ('ONT-B-HR', '인사 B급', 'official_policy', 'base', 'HR', 'B', ARRAY['HR'])")
            await owner.execute(
                "INSERT INTO ontology_concept (concept_id, canonical_term, synonyms, description, dept_owner, related_doc_ids,"
                " security_level, allowed_depts, source_type, is_active)"
                " VALUES ('CON-P-BREL', '비급관련어', '{}', '설명', 'COMMON', ARRAY['ONT-B-HR', 'ONT-C-001'], 'C', ARRAY['ALL_EMP'],"
                " 'manual', TRUE)")
            hidden = ("ONT-B-HR", "ONT-A-HR")
            async with role_pool(db, "rag_app") as pool, http(_make_app(pool)) as client:
                listed = await client.get(f"{REQUESTS}/concepts", headers=FIN)
                assert listed.status_code == 200 and "CON-P-BREL" in listed.text and "CON-T-REL" in listed.text, listed.text
                assert not any(h in listed.text for h in hidden) and "related_doc_ids" not in listed.text

                for values in ({"related_doc_ids": ["ONT-C-001"]}, {"security_level": "D"}, {"allowed_depts": ["FIN"]},
                               {"dept_owner": "FIN"}, {"knowledge_pack": "base"}, {"term_type": "jargon"}, {}):
                    body = {"op": "update", "concept_id": "CON-T-REL", "values": values, "reason": "정리"}
                    _err(await client.post(REQUESTS, json=body, headers=FIN), 422, "VALIDATION_FAILED")
                made = await client.post(REQUESTS, json={"op": "update", "concept_id": "CON-T-REL", "values": {"description": "새 설명"},
                                                         "reason": "정리"}, headers=FIN)
                assert made.status_code == 201 and made.json()["payload"]["before"] == {"description": "설명"}, made.text
                mine = await client.get(f"{REQUESTS}/mine", headers=FIN)
                detail = await client.get(f"{TASKS}/{made.json()['task_id']}")
                for res in (made, mine, detail):
                    assert not any(h in res.text for h in hidden), res.text

                # 새 개념: 소관은 요청자 부서, 다른 부서 소관 · 다른 부서 B 열람 값 · C 인데 부서 열람 값은 422
                for extra in ({"dept_owner": "HR"}, {"dept_owner": "FIN"}, {"security_level": "B", "allowed_depts": ["HR"]},
                              {"security_level": "B", "allowed_depts": ["FIN", "HR"]}, {"security_level": "C", "allowed_depts": ["FIN"]}):
                    _err(await client.post(REQUESTS, json=_create("CON-REQ-X", "다른몫", **extra), headers=FIN), 422, "VALIDATION_FAILED")
                spaced = await client.post(REQUESTS, json=_create("CON-REQ-SP1", "공백 용어"), headers=FIN)
                assert spaced.status_code == 201 and spaced.json()["payload"]["values"]["dept_owner"] == "FIN", spaced.text
                assert spaced.json()["payload"]["values"]["allowed_depts"] == ["ALL_EMP"]
                _err(await client.post(REQUESTS, json=_create("CON-REQ-SP2", "공백용어"), headers=FIN), 409, "CONFLICT", "REQUEST_PENDING")

    asyncio.run(run())


def test_a_concept_from_another_departments_grade_b_document_is_not_offered():
    """B급에서 나온 용어는 비권한자에게 차단(서비스 기획서 v2.0 47줄): 용어의 열람 값이 전 직원이어도 출처가 다른 부서 B급이면 고를 용어에 없고 요청은 없는 용어처럼 404.
    앱의 길로는 생기지 않는 상태라(용어의 열람 값은 출처 문서를 따름) DB 에 직접 넣음."""
    async def run():
        async with isolated_db() as db:
            await _seed(db.owner)
            await _doc(db.owner, "OTHER-B", "B", ["HR"])
            await db.owner.execute(ADD_CONCEPT, "CON-OTHER-B", "다른부서출처", "C", ["ALL_EMP"], "OTHER-B")
            async with role_pool(db, "rag_app") as pool, http(_make_app(pool)) as client:
                listed = await client.get(f"{REQUESTS}/concepts", headers=FIN)
                assert "CON-T-REL" in listed.text and "OTHER-B" not in listed.text and "다른부서출처" not in listed.text
                body = {"op": "update", "concept_id": "CON-OTHER-B", "values": {"description": "새 설명"}, "reason": "정리"}
                _err(await client.post(REQUESTS, json=body, headers=FIN), 404, "NOT_FOUND")
                assert (await client.get(f"{REQUESTS}/mine", headers=FIN)).json()["requests"] == []
    asyncio.run(run())


def test_my_requests_page_by_cursor_without_overlap_when_a_new_request_comes_in():
    """검토 P2-1 재현: 내 요청(최근 순) 첫 쪽 뒤 하나 더 내도 다음 쪽에 겹침 · 빠짐 없음(OFFSET 이면 같은 요청이 또 나옴), 끝 쪽
    (딱 limit 건) next_cursor null. 응답 내용은 저장값 그대로(키 순서 포함)."""
    async def run():
        async with isolated_db() as db:
            owner = db.owner
            await _seed(owner)
            async with role_pool(db, "rag_app") as pool, http(_make_app(pool)) as client:
                for n in range(6):
                    assert (await client.post(REQUESTS, json=_create(f"CON-MINE-{n}", f"내요청{n}"), headers=FIN)).status_code == 201
                newest_first = [r[0] for r in await owner.fetch(
                    "SELECT task_id::text FROM review_task ORDER BY created_at DESC, task_id DESC")]
                first = (await client.get(f"{REQUESTS}/mine", params={"limit": 2}, headers=FIN)).json()
                seen, cursor = [x["task_id"] for x in first["requests"]], first["next_cursor"]
                late = (await client.post(REQUESTS, json=_create("CON-MINE-LATE", "늦은요청"), headers=FIN)).json()["task_id"]
                sizes = [len(seen)]
                while cursor:
                    page = (await client.get(f"{REQUESTS}/mine", params={"limit": 2, "cursor": cursor}, headers=FIN)).json()
                    seen += [x["task_id"] for x in page["requests"]]
                    sizes.append(len(page["requests"]))
                    cursor = page["next_cursor"]
                assert seen == newest_first and sizes == [2, 2, 2] and late not in seen, seen
                _err(await client.get(TASKS, params={"cursor": first["next_cursor"]}), 422, "VALIDATION_FAILED")  # 다른 목록의 커서

                stored = dict(await owner.fetch("SELECT task_id::text, payload_json::text FROM review_task"))
                every = (await client.get(f"{REQUESTS}/mine", params={"limit": 7}, headers=FIN)).json()
                assert every["next_cursor"] is None and every["requests"][0]["task_id"] == late
                for x in every["requests"]:
                    assert json.dumps(x["payload"]) == json.dumps(json.loads(stored[x["task_id"]])), x["task_id"]

    asyncio.run(run())


async def _mine_pages(client, limit):
    """내 요청을 next_cursor 로 끝까지: 쪽마다 task_id 목록."""
    pages, cursor = [], None
    while True:
        res = await client.get(f"{REQUESTS}/mine", params={"limit": limit} | ({"cursor": cursor} if cursor else {}), headers=FIN)
        assert res.status_code == 200, res.text
        pages.append([x["task_id"] for x in res.json()["requests"]])
        if (cursor := res.json()["next_cursor"]) is None:
            return pages


def test_my_requests_hide_those_whose_source_became_outside_grade_a_before_the_limit():
    """PR #215 변경 요청 1: 제출 뒤 출처가 요청자 소속 밖 A급이 되면 내 요청에서 없는 요청처럼 빠짐(후보 목록과 같은 조회라 LIMIT
    앞에서 거름, 결정된 요청도). 요청자 부서가 열람 부서에 들거나 다시 C 면 보임. 새 개념 요청의 키가 숨긴 개념 ID 와 같아도 보임.
    제출하는 사이 출처가 숨길 문서가 되면 404 이고 행도 남지 않음."""
    async def run():
        async with isolated_db() as db:
            owner = db.owner
            await _seed(owner)
            await apply_increment(owner, "20261209_01_review_task_update_grant")
            await _doc(owner, "MINE-SRC", "C", ["ALL_EMP"])
            for n in range(3):
                await owner.execute(ADD_CONCEPT, f"숨김{n}", f"숨김어{n}", "C", ["ALL_EMP"], "MINE-SRC")
                await owner.execute(ADD_CONCEPT, f"CON-MV-{n}", f"보임어{n}", "C", ["ALL_EMP"], None)
            async with role_pool(db, "rag_app") as pool, http(_make_app(pool)) as client:
                async def submit(body):
                    res = await client.post(REQUESTS, json={"reason": "정리"} | body, headers=FIN)
                    assert res.status_code == 201, res.text
                    return res.json()["task_id"]

                hidden = []  # 숨길 요청이 사이사이에(오래된 순 보임 · 숨김 · 보임 · 숨김 · 새 개념 · 보임 · 숨김)
                for n in range(3):
                    await submit({"op": "revoke", "concept_id": f"CON-MV-{n}"})
                    hidden.append(await submit({"op": "update", "concept_id": f"숨김{n}", "values": {"description": "새 설명"}}))
                    if n == 1:
                        await submit(_create("CON-MV-NEW", "숨김0"))  # 대상 ID = candidate_key("숨김0") = 숨길 개념 ID
                assert (await client.post(f"{TASKS}/{hidden[1]}/reject", json={"reason": "중복"})).status_code == 200
                newest = [r[0] for r in await owner.fetch("SELECT task_id::text FROM review_task ORDER BY created_at DESC, task_id DESC")]
                for level, depts, shown in (("A", ["HR"], [t for t in newest if t not in hidden]),
                                            ("A", ["FIN", "HR"], newest), ("C", ["ALL_EMP"], newest)):
                    await owner.execute(SET_DOC, "MINE-SRC", level, depts)
                    pages = await _mine_pages(client, 2)
                    assert sum(pages, []) == shown, (level, depts, pages)
                    assert [len(p) for p in pages] == [len(shown[i:i + 2]) for i in range(0, len(shown), 2)], pages
                    every = await client.get(f"{REQUESTS}/mine", params={"limit": 50}, headers=FIN)
                    assert any(s in every.text for s in ("숨김1", "숨김2", "원래 설명")) == (shown == newest), every.text

                # 제출 INSERT 뒤 같은 트랜잭션에서 출처가 A(HR)가 됨(픽스처 트리거): 제출 응답도 같은 조회라 404, 행 · 문서 그대로
                await owner.execute("""
                    CREATE FUNCTION fixture_hide_source() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER AS $$
                    BEGIN UPDATE document SET security_level = 'A', allowed_depts = ARRAY['HR'] WHERE doc_id = 'MINE-SRC'; RETURN NEW; END $$;
                    CREATE TRIGGER hide_source AFTER INSERT ON review_task FOR EACH ROW EXECUTE FUNCTION fixture_hide_source();
                """)
                _err(await client.post(REQUESTS, json={"op": "revoke", "concept_id": "숨김1", "reason": "정리"}, headers=FIN),
                     404, "NOT_FOUND")
                assert await owner.fetchval("SELECT count(*) FROM review_task") == len(newest)
                assert await owner.fetchval("SELECT security_level FROM document WHERE doc_id = 'MINE-SRC'") == "C"

    asyncio.run(run())


def test_create_request_does_not_take_related_doc_ids():
    """새 개념 요청은 관련 문서를 받지 않음(값 · 빈 목록 · null 모두 422, error.field). 다른 부서 B급 문서를 단 개념이 승인으로
    생기지 않게 — 관련 문서는 승인 뒤 관리자가 용어 사전 수정으로 붙임. 막힌 제출은 review_task 행도 없음."""
    async def run():
        async with isolated_db() as db:
            owner = db.owner
            await _seed(owner)
            async with role_pool(db, "rag_app") as pool, http(_make_app(pool)) as client:
                for related in (["ONT-C-001"], [], None):
                    body = _create("CON-REQ-REL", "관련요청어", related_doc_ids=related)
                    assert _err(await client.post(REQUESTS, json=body, headers=FIN), 422, "VALIDATION_FAILED")["field"] == "related_doc_ids"
                assert await owner.fetchval("SELECT count(*) FROM review_task WHERE target_type = 'concept_request'") == 0
                ok = await client.post(REQUESTS, json=_create("CON-REQ-REL", "관련요청어"), headers=FIN)
                assert ok.status_code == 201 and "related_doc_ids" not in ok.json()["payload"]["values"], ok.text

    asyncio.run(run())


def test_broken_text_is_422_with_field_on_add_update_and_request():
    """짝 없는 서로게이트(JSON `\\ud800`)는 UTF-8 로 DB 에 못 감: 글자 칸마다 error.field 가 붙은 422, 사전 · 후보 행은 그대로."""
    bad = "\ud800x"

    def raw(body, headers=None):  # httpx 의 json= 은 서로게이트를 못 보내 escape 한 JSON 을 그대로 보냄
        return {"content": json.dumps(body).encode(), "headers": {"content-type": "application/json"} | (headers or {})}

    async def run():
        async with isolated_db() as db:
            owner = db.owner
            await _seed(owner)
            await apply_increment(owner, "20261209_01_review_task_update_grant")
            before = await owner.fetchval(f"SELECT {SNAPSHOT}")
            async with role_pool(db, "rag_app") as pool, http(_make_app(pool)) as client:
                add = {"concept_id": "CON-BAD-001", "canonical_term": "깨진글자", "description": "설명"}
                for field in ("canonical_term", "synonyms", "description", "related_doc_ids", "dept_owner"):
                    value = [bad] if field in ("synonyms", "related_doc_ids") else bad
                    for method, path, body in (("POST", CONCEPTS, add | {field: value}),
                                               ("PATCH", f"{CONCEPTS}/CON-T-REL", {field: value})):
                        res = await client.request(method, path, **raw(body))
                        assert _err(res, 422, "VALIDATION_FAILED")["field"] == field, (method, field)
                for field in ("canonical_term", "synonyms", "description"):
                    value = [bad] if field == "synonyms" else bad
                    for body in (_create("CON-BAD-002", "깨진요청") | {"values": add | {field: value}},
                                 {"op": "update", "concept_id": "CON-T-REL", "values": {field: value}, "reason": "정리"}):
                        res = await client.post(REQUESTS, **raw(body, FIN))
                        assert _err(res, 422, "VALIDATION_FAILED")["field"] == field, (body["op"], field)
            assert await owner.fetchval(f"SELECT {SNAPSHOT}") == before

    asyncio.run(run())


async def _approvable(owner, concepts):
    """승인까지 되는 준비(결정 열 · 내용 열 권한)와 개념들: (개념 ID, 등급, 부서, 출처 문서 ID 또는 None). 출처는 같은 등급 · 부서."""
    await _seed(owner)
    for increment in ("20261209_01_review_task_update_grant", CONTENT_INCREMENT):
        await apply_increment(owner, increment)
    for concept_id, level, depts, source in concepts:
        if source:
            await _doc(owner, source, level, depts)
        await owner.execute(ADD_CONCEPT, concept_id, f"범위어{concept_id}", level, depts, source)


async def _submit(client, op, concept_id):
    body = {"op": op, "concept_id": concept_id, "reason": "정리"} | ({"values": {"description": "새 설명"}} if op == "update" else {})
    made = await client.post(REQUESTS, json=body, headers=FIN)
    assert made.status_code == 201 and "scope" not in made.text, made.text
    return made.json()["task_id"]


@pytest.mark.parametrize("op", ["update", "revoke"])
def test_requests_whose_reading_scope_changed_are_not_approved(op):
    """PR #215 변경 요청 2 · 3: 요청 뒤 개념의 등급 · 열람 부서나 출처 문서의 등급 · 부서가 바뀌면 승인 409 CONCEPT_CHANGED(바뀐 값은
    알리지 않음), 개념 · dict_update · 후보 그대로이고 반려는 됨. 요청 때와 똑같이 돌아오거나 부서 순서만 다르면 200.
    요청 때 열람 범위(scope)는 제출 · 내 요청 · 승인 · 반려 응답 어디에도 없음."""
    async def run():
        async with isolated_db() as db:
            owner = db.owner
            await _approvable(owner, [(f"CON-{n}", level, depts, f"SRC-{n}" if source else None)
                                      for n, level, depts, source, *_ in CHANGES])
            async with role_pool(db, "rag_app") as pool, http(_make_app(pool)) as client:
                tasks = {name: await _submit(client, op, f"CON-{name}") for name, *_ in CHANGES}
                assert "scope" not in (await client.get(f"{REQUESTS}/mine", headers=FIN)).text
                for name, _, _, _, steps, approver, status in CHANGES:
                    for target, level, depts in steps:
                        sql, key = (SET_DOC, f"SRC-{name}") if target == "doc" else (SET_CONCEPT, f"CON-{name}")
                        await owner.execute(sql, key, level, depts)
                    row = await owner.fetchval(CONCEPT_ROW, f"CON-{name}")
                    res = await client.post(f"{TASKS}/{tasks[name]}/approve", headers=_as(approver))
                    assert res.status_code == status and "scope" not in res.text, (name, res.text)
                    if status == 200:
                        assert [a["op"] for a in await _audits(owner, f"CON-{name}")] == [op], name
                        continue
                    assert _err(res, 409, "CONFLICT", "CONCEPT_CHANGED")["detail"] == {"reason": "CONCEPT_CHANGED"}
                    assert (await owner.fetchval(CONCEPT_ROW, f"CON-{name}"), await _audits(owner, f"CON-{name}"),
                            await _status(owner, tasks[name])) == (row, [], "pending"), name
                    rej = await client.post(f"{TASKS}/{tasks[name]}/reject", json={"reason": "범위 바뀜"}, headers=_as(approver))
                    assert rej.status_code == 200 and rej.json()["status"] == "rejected" and "scope" not in rej.text, rej.text

    asyncio.run(run())


async def _during_doc_change(owner, doc_id, call):
    """다른 연결이 출처 문서를 A(HR)로 바꾸고 커밋하지 않은 동안 call 을 부르고, 그 요청이 잠금을 기다리는 것을 본 뒤 커밋."""
    async with owner.transaction():
        await owner.execute(SET_DOC, doc_id, "A", ["HR"])
        pending = asyncio.create_task(call())
        for _ in range(100):
            if await owner.fetchval(LOCK_WAITS) == 1:
                break
            await asyncio.sleep(0.05)
        assert await owner.fetchval(LOCK_WAITS) == 1 and not pending.done()
    return await asyncio.wait_for(pending, 10)


@pytest.mark.parametrize("op", ["update", "revoke"])
def test_approval_and_direct_edit_wait_for_an_open_document_grade_change(op):
    """잠금 순서(사전 → 출처 문서 행 → 개념 행, 문서 등급 변경과 같은 순서): 다른 연결이 출처 문서를 A(HR)로 바꾸고 커밋하지 않은
    동안 부른 승인은 기다렸다가 409 CONCEPT_CHANGED(HR 관리자, 교착 없음), 관리자의 바로 고치기 · 회수는 기다렸다가 지금 규칙대로
    404(HR 아닌 관리자에게 숨긴 개념). 바뀌지 않은 요청을 두 관리자가 함께 승인하면 하나만 200."""
    async def run():
        async with isolated_db() as db:
            owner = db.owner
            await _approvable(owner, [("CON-W-APP", "C", ["ALL_EMP"], "SRC-W-APP"), ("CON-W-DIR", "C", ["ALL_EMP"], "SRC-W-DIR"),
                                      ("CON-W-RACE", "C", ["ALL_EMP"], None)])
            async with role_pool(db, "rag_app") as pool, http(_make_app(pool)) as client:
                task = await _submit(client, op, "CON-W-APP")
                res = await _during_doc_change(owner, "SRC-W-APP", lambda: client.post(f"{TASKS}/{task}/approve", headers=_as("chief")))
                _err(res, 409, "CONFLICT", "CONCEPT_CHANGED")
                assert (await _audits(owner, "CON-W-APP"), await _status(owner, task)) == ([], "pending")

                direct = {"update": lambda: client.patch(f"{CONCEPTS}/CON-W-DIR", json={"description": "바로 고침"}),
                          "revoke": lambda: client.post(f"{CONCEPTS}/CON-W-DIR/revoke", json={"reason": "안 씀"})}[op]
                _err(await _during_doc_change(owner, "SRC-W-DIR", direct), 404, "NOT_FOUND")
                assert await _audits(owner, "CON-W-DIR") == []

                race = await _submit(client, op, "CON-W-RACE")
                results = await asyncio.gather(*(client.post(f"{TASKS}/{race}/approve", headers=_as(a)) for a in ("admin", "admin_hr")))
                assert sorted(r.status_code for r in results) == [200, 409]
                _err(next(r for r in results if r.status_code == 409), 409, "CONFLICT", "CANDIDATE_DECIDED")
                assert [a["op"] for a in await _audits(owner, "CON-W-RACE")] == [op]

    asyncio.run(run())


def test_source_documents_refuse_null_dept_items_so_submit_and_approval_never_read_them(monkeypatch):
    """PR #215 검토 P3-1: 문서 allowed_depts 의 NULL 원소는 DB 가 거부(chk_document_allowed_depts_items)하므로, 출처 문서의
    열람 부서를 정렬하는 제출 · 승인이 500 이 되던 길(검토 재현 A3 · A8, 개념이 꺼지는 A급 출처)이 생기지 않음."""
    monkeypatch.setitem(CONTEXTS, "admin_fin", _ctx("ADMIN", "FIN"))

    async def run():
        async with isolated_db() as db:
            owner = db.owner
            await _approvable(owner, [])
            await _doc(owner, "SRC-NUL", "A", ["FIN"])
            await owner.execute(ADD_CONCEPT.replace("TRUE)", "FALSE)"), "CON-NUL", "널어", "C", ["ALL_EMP"], "SRC-NUL")
            async with role_pool(db, "rag_app") as pool, http(_make_app(pool)) as client:
                task = await _submit(client, "revoke", "CON-NUL")
                for depts in (["FIN", None], [None]):
                    with pytest.raises(asyncpg.CheckViolationError) as refused:  # A3: 처음부터 그런 출처로 넣는 길
                        await owner.execute("INSERT INTO document (doc_id, title, doc_type, knowledge_pack, dept_owner, security_level,"
                                            " allowed_depts) VALUES ('SRC-NUL2', 't', 'official_policy', 'base', 'FIN', 'A', $1)", depts)
                    assert refused.value.constraint_name == "chk_document_allowed_depts_items"
                    with pytest.raises(asyncpg.CheckViolationError) as refused:  # A8: 요청 뒤 열람 부서를 바꾸는 rag_app
                        await pool.execute(SET_DOC, "SRC-NUL", "A", depts)
                    assert refused.value.constraint_name == "chk_document_allowed_depts_items"
                res = await client.post(f"{TASKS}/{task}/approve", headers=_as("chief"))
                assert res.status_code == 200, res.text
                assert [a["op"] for a in await _audits(owner, "CON-NUL")] == ["revoke"]

    asyncio.run(run())


def test_mine_keeps_own_requests_and_hides_unseen_before_after_dept_move_and_narrowing(monkeypatch):
    """검토 6 P2: FIN 부서장이 낸 출처 없는 B/FIN 새 개념 요청과 수정 요청은 부서 이동 · 개념 열람 값 축소 뒤에도
    내 요청 목록에서 커서 계약대로 유지되며 보낸 값(values)은 남고 볼 수 없는 과거 개념 글(before)만 가림."""
    monkeypatch.setitem(CONTEXTS, "fin_moved", _ctx("DEPT_MANAGER", "HR"))

    async def run():
        async with isolated_db() as db:
            owner = db.owner
            await _seed(owner)
            await owner.execute(ADD_CONCEPT, "CON-MINE-FINB", "재무전용어", "B", ["FIN"], None)
            async with role_pool(db, "rag_app") as pool, http(_make_app(pool)) as client:
                r_new = await client.post(
                    REQUESTS,
                    json=_create("CON-MINE-NEW", "재무새용어", security_level="B", allowed_depts=["FIN"]),
                    headers=FIN,
                )
                assert r_new.status_code == 201, r_new.text
                r_upd = await client.post(
                    REQUESTS,
                    json={"op": "update", "concept_id": "CON-MINE-FINB", "values": {"description": "내가 보낸 수정안"}, "reason": "수정"},
                    headers=FIN,
                )
                assert r_upd.status_code == 201, r_upd.text
                r_rev = await client.post(
                    REQUESTS,
                    json={"op": "revoke", "concept_id": "CON-T-REL", "reason": "회수"},
                    headers=FIN,
                )
                assert r_rev.status_code == 201, r_rev.text
                t_new, t_upd, t_rev = r_new.json()["task_id"], r_upd.json()["task_id"], r_rev.json()["task_id"]

                # 요청자가 HR 로 이동하고 CON-MINE-FINB 는 LGL 전용으로 축소
                await owner.execute(SET_CONCEPT, "CON-MINE-FINB", "B", ["LGL"])

                # 커서 페이지네이션(limit=2)으로 끝까지 읽어도 3건 모두 유지
                pages, items, cursor = [], {}, None
                while True:
                    res = await client.get(
                        f"{REQUESTS}/mine",
                        params={"limit": 2} | ({"cursor": cursor} if cursor else {}),
                        headers=_as("fin_moved"),
                    )
                    assert res.status_code == 200, res.text
                    assert "원래 설명" not in res.text
                    body = res.json()
                    pages.append([x["task_id"] for x in body["requests"]])
                    for x in body["requests"]:
                        items[x["task_id"]] = x
                    if (cursor := body["next_cursor"]) is None:
                        break
                assert [len(p) for p in pages] == [2, 1] and sum(pages, []) == [t_rev, t_upd, t_new]
                assert items[t_new]["payload"]["values"]["canonical_term"] == "재무새용어"
                assert items[t_upd]["payload"]["values"]["description"] == "내가 보낸 수정안"
                assert "before" not in items[t_upd]["payload"]
                assert items[t_rev]["payload"]["before"] == {"status": "approved"}

                # 관리자 후보 목록(HR ADMIN)에서는 여전히 B/FIN 새 개념 · B/LGL 수정 후보 모두 숨김
                adm_ids = {x["task_id"] for x in (await client.get(TASKS, headers=_as("admin_hr"))).json()["candidates"]}
                assert t_new not in adm_ids and t_upd not in adm_ids and t_rev in adm_ids

    asyncio.run(run())
