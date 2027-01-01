"""회사가 `feature_permissions` 를 저장한 뒤 다시 시작하지 않은 채: 화면의 목록과 경로의 문이 같은지, 부서 묶음이 신고 · 추천 질문에 듣는지, 옛 설정만 있는 회사가 그대로인지. 실제 두 앱."""
import asyncio
import json

import pytest
from feature_rules import feature_rules, without
from integration_common import keep_process_dictionary  # noqa: F401 (저절로 도는 fixture)
from test_api_policy_settings import _policy_audits, _put_setting
from test_company_roles import server_apps
from test_company_view_rules import DOCS, POLICIES, UPLOAD, USERS, file_of, mark, save

from rag_shared.current_version import today_kst
from rag_shared.policy.features import FEATURES
from rag_shared.policy_settings import DEFAULTS, KEYS

KEY, DAY = "feature_permissions", today_kst().isoformat()
# 일 → 그 화면의 주소. 쓰기는 권한을 지나 422 나 404 로 끝나는 것만
SCREENS = {
    "view_audit": [("GET", f"/admin/v1/audit-logs?from={DAY}&to={DAY}"), ("GET", f"/admin/v1/audit-logs/export?from={DAY}&to={DAY}")],
    "edit_dictionary": [("GET", "/admin/v1/ontology/concepts"), ("POST", "/admin/v1/ontology/concepts"), ("PATCH", "/admin/v1/ontology/concepts/NONE"), ("POST", "/admin/v1/ontology/concepts/NONE/revoke"),
                        ("GET", "/admin/v1/ontology/candidates"), ("GET", f"/admin/v1/ontology/candidates/{USERS[0]}"), ("POST", f"/admin/v1/ontology/candidates/{USERS[0]}/approve"), ("POST", f"/admin/v1/ontology/candidates/{USERS[0]}/reject"),
                        ("GET", "/admin/v1/ontology/relations"), ("POST", f"/admin/v1/ontology/relations/{USERS[0]}/revoke"), ("POST", f"/admin/v1/ontology/relations/{USERS[0]}/restore"),
                        ("GET", "/admin/v1/ontology/unregistered-terms"), ("GET", "/admin/v1/ontology/relation-types"), ("POST", "/admin/v1/ontology/relation-types"), ("PATCH", "/admin/v1/ontology/relation-types/none")],
    "review_feedback": [("GET", "/admin/v1/feedback"), ("GET", f"/admin/v1/feedback/{USERS[0]}"), ("PATCH", f"/admin/v1/feedback/{USERS[0]}")],
    "export_golden": [("GET", "/admin/v1/feedback/golden-candidates/export")],
    "manage_packs": [("GET", "/admin/v1/packs"), ("PUT", "/admin/v1/packs/active"), ("POST", "/admin/v1/packs/reauth")],
    "edit_dept_questions": [("PUT", "/admin/v1/departments/NONE/ojt-questions")],
    "edit_public_questions": [("PUT", "/admin/v1/ojt/public-questions")],
    "edit_settings": [("PUT", f"{POLICIES}/{key}") for key in ("feedback_policy", "ontology_policy", "nope")],
    "view_uploads": [],  # 접수 앱의 주소이고 막히면 404 라 `others_upload` 로 봄
    "review_knowledge": [("GET", "/admin/v1/conflicts"), ("POST", "/admin/v1/conflicts"), ("PATCH", f"/admin/v1/conflicts/{USERS[0]}"), ("POST", f"/admin/v1/conflicts/{USERS[0]}/confirm"),
                         ("POST", f"/admin/v1/conflicts/{USERS[0]}/revoke"),
                         ("GET", "/admin/v1/conflicts/candidates"), ("GET", f"/admin/v1/conflicts/candidates/{USERS[0]}"), ("POST", f"/admin/v1/conflicts/candidates/{USERS[0]}/approve"),
                         ("POST", f"/admin/v1/conflicts/candidates/{USERS[0]}/reject"), ("GET", f"/admin/v1/review-tasks/{USERS[0]}"), ("POST", f"/admin/v1/review-tasks/{USERS[0]}/decision")],
    "manage_departments": [("GET", "/admin/v1/departments"), ("POST", "/admin/v1/departments"), ("PATCH", "/admin/v1/departments/NONE")],
}
RULES = {
    "기본값": DEFAULTS[KEY], "모두 끔": feature_rules(), "시스템 관리자에게서 감사 · 사전을 뺌": without("view_audit", "edit_dictionary"),
    "사원에게 저마다": feature_rules(*(({"roles": ["EMPLOYEE"], "depts": [dept]}, "all", list(names)) for dept, names in (("FIN", FEATURES[:4]), ("LGL", FEATURES[4:]))), ("NEW_HIRE", ["FIN"], ["review_feedback"])),
}


async def others_upload(intake) -> str:
    """인사팀장이 올린 전 직원 공개 문서의 작업. 문서가 보이지 않아 막히는 일은 `test_the_uploads_of_others_...` 가 봄."""
    return await uploaded(intake, "mgr_hr", "V-ALL-C")


async def uploaded(intake, actor: str, doc: str, new: str = "") -> str:
    """올린 작업의 주소. `new` 는 `doc` 과 값이 같은 새 문서의 번호."""
    form = {"mode": "new"} if new else {"mode": "new_version", "doc_id": doc}
    r = await intake.post(UPLOAD, headers={"x-actor": actor}, data=form, files={"file": ("a.md", file_of(doc).replace(doc, new or doc).encode())})
    assert r.status_code == 202, r.text
    return r.json()["status_url"]


def test_every_job_has_its_screens():
    assert tuple(SCREENS) == FEATURES


@pytest.mark.parametrize("name", RULES)
def test_the_list_for_the_screen_and_the_doors_agree(monkeypatch, name):
    async def run():
        async with server_apps(monkeypatch) as (_, client, intake):
            job = await others_upload(intake)
            if RULES[name] != DEFAULTS[KEY]:
                await save(client, KEY, RULES[name].model_dump(mode="json"))
            opened = set()
            for actor in ("company_admin", "admin", "mgr_fin", "emp_fin", "emp_lgl", "new_hr"):
                head = {"x-actor": actor}
                listed = (await client.get("/api/v1/ui/context", headers=head)).json()["workflow_capabilities"]["features"]
                for feature, doors in SCREENS.items():
                    for method, path in doors:
                        r = await client.request(method, path, headers=head, **({} if method == "GET" else {"json": {}}))
                        refused = r.status_code == 403 and r.json()["error"]["code"] == "ROLE_REQUIRED"
                        assert refused == (feature not in listed) and r.status_code < 500, (actor, method, path, r.status_code, r.text[:200])
                questions = await client.get("/admin/v1/ojt/questions", headers=head)
                assert (questions.status_code == 200) == bool({"edit_dept_questions", "edit_public_questions"} & set(listed)), actor
                policies = await client.get(POLICIES, headers=head)
                assert (policies.status_code == 200) == (actor == "company_admin" or "edit_settings" in listed), actor  # 권한 설정은 `roles` 의 `edit_permissions`
                upload = await intake.get(job, headers=head)
                assert upload.status_code == (200 if "view_uploads" in listed else 404), actor
                opened |= {(actor, feature) for feature in listed}
            assert {feature for actor, feature in opened if actor == "company_admin"} == set(FEATURES)
            assert name != "모두 끔" or {actor for actor, _ in opened} == {"company_admin"}
    asyncio.run(run())


def test_departments_of_the_rules_bound_the_reports_and_the_questions(monkeypatch):
    """재무팀장이 재무 · 법무의 신고를, 인사팀 신입 한 사람이 인사팀 질문을 맡음."""
    rules = feature_rules(("DEPT_MANAGER", "own_dept", ["review_feedback"]), ({"roles": ["DEPT_MANAGER"], "depts": ["FIN"]}, ["LGL"], ["review_feedback"]),
                          ({"roles": ["NEW_HIRE"], "users": [str(USERS[3])]}, ["HR"], ["edit_dept_questions"]), ("EMPLOYEE", "all", ["edit_public_questions"]))

    async def run():
        async with server_apps(monkeypatch) as (owner, client, _):
            async def owners(actor):
                rows = (await client.get("/admin/v1/feedback", headers={"x-actor": actor}, params={"limit": 50})).json()["feedback"]
                return {row["question"].removeprefix("신고 ") for row in rows}
            assert (await owners("mgr_fin"), await owners("mgr_hr"), await owners("admin")) == ({"FIN"}, {"HR"}, {"FIN", "HR", "LGL"})
            await save(client, KEY, rules.model_dump(mode="json"))
            assert (await owners("mgr_fin"), await owners("mgr_hr")) == ({"FIN", "LGL"}, {"HR"})
            fid = await owner.fetchval("SELECT feedback_id FROM answer_feedback WHERE answer_snapshot = $1", f"답변 {mark('V-HR-B')}")
            assert (await client.get(f"/admin/v1/feedback/{fid}", headers={"x-actor": "mgr_fin"})).status_code == 404

            async def edit(actor, path):
                return (await client.put(f"/admin/v1/{path}", headers={"x-actor": actor}, json={"questions": ["하나", "둘", "셋"]})).status_code
            assert [await edit("new_hr", f"departments/{dept}/ojt-questions") for dept in ("HR", "FIN", "NONE")] == [200, 404, 404]
            assert [await edit(actor, "departments/HR/ojt-questions") for actor in ("mgr_hr", "admin", "emp_fin")] == [403] * 3
            assert (await edit("new_hr", "ojt/public-questions"), await edit("emp_fin", "ojt/public-questions")) == (403, 200)
            seen = {actor: (await client.get("/admin/v1/ojt/questions", headers={"x-actor": actor})).json() for actor in ("new_hr", "emp_fin")}
            assert ([d["dept_code"] for d in seen["new_hr"]["departments"]], seen["new_hr"]["public"]) == (["HR"], None)
            assert (seen["emp_fin"]["departments"], seen["emp_fin"]["public"]) == ([], ["하나", "둘", "셋"])
    asyncio.run(run())


def test_the_settings_and_the_uploads_of_others_follow_the_company_rules(monkeypatch):
    """시스템 관리자에게서 두 일을 빼 재무팀 사원에게 준 회사. 다시 시작하지 않은 두 앱에 곧바로 들음."""
    given = {"rules": [*without("edit_settings", "view_uploads").model_dump(mode="json")["rules"],
                       *feature_rules(({"roles": ["EMPLOYEE"], "depts": ["FIN"]}, "all", ["edit_settings", "view_uploads"])).model_dump(mode="json")["rules"]]}
    editors = [key for key in KEYS if key.endswith("_permissions")]

    async def run():
        async with server_apps(monkeypatch) as (owner, client, intake):
            job = await others_upload(intake)

            async def answers(actor):
                """(고치기 둘, 남의 작업과 그 진행, 보이는 설정)"""
                head = {"x-actor": actor}
                rows = {i["key"]: i for i in (await client.get(POLICIES, headers=head)).json().get("items", ())}
                puts = [await client.put(f"{POLICIES}/{key}", headers=head, json={"version": 99, "value": {}, "reason": "권한만 봄"}) for key in ("feedback_policy", "ontology_policy")]
                return [r.status_code for r in puts], (await intake.get(job, headers=head)).status_code, list(rows)
            rest = [key for key in KEYS if key not in (*editors, "roles")]
            before = {"admin": ([409, 409], 200, rest), "company_admin": ([409, 409], 200, list(KEYS)), "emp_fin": ([403, 403], 404, []), "mgr_hr": ([403, 403], 200, [])}
            assert {actor: await answers(actor) for actor in before} == before
            await save(client, KEY, given)
            after = before | {"admin": ([403, 403], 404, []), "emp_fin": ([409, 409], 200, rest)}
            assert {actor: await answers(actor) for actor in after} == after
            assert (await intake.get(f"{job}/events", headers={"x-actor": "admin"})).status_code == 404
            for key in ("roles", KEY):
                r = await client.put(f"{POLICIES}/{key}", headers={"x-actor": "emp_fin"}, json={"version": 0, "value": {}, "reason": "권한만 봄"})
                assert (r.status_code, r.json()["error"]["code"]) == (403, "ROLE_REQUIRED")
            assert await save(client, "ontology_policy", {}, actor="emp_fin") is None
            # 앱이 아직 다시 읽지 않은 동안 거둔 권한: 역할 이름이 든 설정은 줄을 선 뒤의 값으로 막음
            await _put_setting(owner, KEY, without("edit_settings").model_dump_json())
            assert (await answers("emp_fin"))[0] == [409, 403]
    asyncio.run(run())


def test_the_uploads_of_others_show_the_document_only_in_sight(monkeypatch):
    """`view_uploads` 가 닿는 작업은 처리 여부를 보고, 어느 문서인지는 그 문서를 볼 수 있을 때만. 문서 행이 아직 없는 새 문서와 접수 기록이 없는 작업도."""
    async def run():
        async with server_apps(monkeypatch) as (owner, client, intake):
            jobs = {doc: await uploaded(intake, actor, doc) for actor, doc in (("mgr_hr", "V-ALL-C"), ("mgr_hr", "V-HR-A"), ("mgr_lgl", "V-LGL-A"), ("mgr_lgl", "V-LGL-B"))}
            jobs["새 문서"] = await uploaded(intake, "mgr_fin", "V-FIN-B", new="IT-FIN-901")
            lost = await owner.fetchval("INSERT INTO pipeline_job_result (job_id, job_type, doc_lineage_key, outcome, result_code) VALUES (gen_random_uuid(), 'ingest', 'V-FIN-B', 'abandoned', 'OPS:RAW_PUT_FAILED') RETURNING job_id")
            jobs["접수 기록 없음"] = f"{UPLOAD}/{lost}"

            async def seen(actor):
                head = {"x-actor": actor}
                """문서까지 보이는 작업과, 처리 여부만 보이는 작업."""
                out, blind, missing = set(), set(), await intake.get(f"{UPLOAD}/{USERS[0]}", headers=head)
                for name, url in jobs.items():
                    r = await intake.get(url, headers=head)
                    if r.status_code == 200:
                        (out if r.json()["doc_id"] else blind).add(name)
                        assert r.json()["doc_id"] or not [doc for doc in (*DOCS, "IT-FIN-901") if doc in r.text], (actor, name)
                        continue
                    for reply in (r, await intake.get(f"{url}/events", headers=head)):  # 열리는 SSE 는 끝나지 않는 작업이라 단위 시험이 봄
                        told = [{k: v for k, v in x.json()["error"].items() if k != "trace_id"} for x in (reply, missing)]
                        assert (reply.status_code, told[0]) == (404, told[1]), (actor, name)
                return out, blind
            everyone_else = {"company_admin": (set(jobs), set()), "mgr_hr": ({"V-ALL-C", "V-HR-A"}, set()), "mgr_lgl": ({"V-LGL-A", "V-LGL-B"}, set()), "emp_fin": (set(), set())}
            before = everyone_else | {"admin": ({"V-ALL-C"}, {"V-HR-A", "V-LGL-A", "V-LGL-B", "새 문서", "접수 기록 없음"}), "mgr_fin": ({"새 문서"}, set())}  # 기본 HR 시스템 관리자는 공개 + 자기 부서 B만 봄
            assert {actor: await seen(actor) for actor in before} == before

            await save(client, KEY, feature_rules(("DEPT_MANAGER", "own_dept", ["view_uploads"]), ({"roles": ["EMPLOYEE"], "depts": ["FIN"]}, ["LGL", "HR"], ["view_uploads"])).model_dump(mode="json"))
            after = everyone_else | {"admin": (set(), set()), "mgr_fin": ({"새 문서", "접수 기록 없음"}, set()), "emp_fin": ({"V-ALL-C"}, {"V-HR-A", "V-LGL-A", "V-LGL-B"})}
            assert {actor: await seen(actor) for actor in after} == after
            await owner.execute("UPDATE document SET dept_owner = 'FIN', allowed_depts = '{FIN}', security_level = 'B' WHERE doc_id = 'V-LGL-B'")  # 문서의 지금 값으로
            assert "V-LGL-B" in (await seen("mgr_fin"))[0]

            # 올리기 규칙이 하나도 없는 회사: 일을 받은 사람은 그대로 보고, 받지 않은 사람은 작업이 있든 없든 같은 403
            await save(client, "upload_review_permissions", DEFAULTS["upload_review_permissions"].model_dump(mode="json") | {"rules": []}, actor="company_admin")
            assert await seen("emp_fin") == ({"V-ALL-C"}, {"V-HR-A", "V-LGL-A"})
            for url in (*jobs.values(), f"{UPLOAD}/{USERS[0]}"):
                r = await intake.get(url, headers={"x-actor": "admin"})
                assert (r.status_code, r.json()["error"]["code"]) == (403, "ROLE_REQUIRED")
    asyncio.run(run())


def test_a_company_with_only_the_old_row_keeps_its_rules_until_it_saves(monkeypatch):
    """감사를 비우고 신고를 사원에게 넘긴 회사. 옛 설정에 없던 일은 기본 줄대로이고, 옛 이름으로는 저장되지 않음."""
    async def run():
        async with server_apps(monkeypatch) as (owner, client, intake):
            job = await others_upload(intake)
            await _put_setting(owner, "admin_features", json.dumps({"audit_logs": {"roles": []}, "feedback_review": {"roles": {"EMPLOYEE": {"scope": "own_dept"}}}}))
            head = {"x-actor": "admin"}
            assert (await client.put(f"{POLICIES}/ontology_policy", headers=head, json={"version": 0, "value": {}, "reason": "다시 읽게 함"})).status_code == 200
            await save(client, "input_pii_policy", DEFAULTS["input_pii_policy"].model_dump(mode="json"))  # 접수 앱도 옛 줄을 다시 읽음
            assert [(await intake.get(job, headers={"x-actor": actor})).status_code for actor in ("admin", "emp_fin")] == [200, 404]

            async def listed(actor):
                return (await client.get("/api/v1/ui/context", headers={"x-actor": actor})).json()["workflow_capabilities"]["features"]
            assert await listed("admin") == ["edit_dictionary", "export_golden", "manage_packs", "edit_dept_questions", "edit_public_questions", "edit_settings", "view_uploads", "review_knowledge", "manage_departments"]
            assert (await listed("mgr_fin"), await listed("emp_fin")) == (["edit_dept_questions", "review_knowledge"], ["review_feedback"])
            chief = {"x-actor": "company_admin"}
            item = next(i for i in (await client.get(POLICIES, headers=chief)).json()["items"] if i["key"] == KEY)
            assert (item["version"], item["is_default"], item["is_valid"]) == (0, False, True)
            r = await client.put(f"{POLICIES}/admin_features", headers=chief, json={"version": 1, "value": {}, "reason": "옛 이름"})
            assert (r.status_code, r.json()["error"]["detail"]) == (409, {"reason": "SETTING_MOVED", "moved_to": KEY})
            await save(client, KEY, DEFAULTS[KEY].model_dump(mode="json"))
            assert await listed("admin") == list(FEATURES) and await listed("emp_fin") == []
            saved = (await _policy_audits(owner))[-1]
            assert (saved["key"], saved["before_version"], saved["before"]) == (KEY, 0, item["value"])
    asyncio.run(run())
