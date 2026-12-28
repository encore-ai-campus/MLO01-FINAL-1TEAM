"""회사마다 다르게 조립한 규칙에서 접수 앱의 답과 감사: 회사 예, 화면이 `upload_rules` 로 내는 답과 같은지, 무작위 규칙에서 소속 밖 A급이 안 열리는지."""
import asyncio
import random

import pytest
from convert_files import docx, hwpx
from company_rules import ADMIN, COMPANIES, DIRECT, NO_DIRECT, company, new_setting, read_by_hand
from old_workflow_policy import DEFAULT_WORKFLOW_POLICY, read_old
from test_upload_rules_before import DEPTS_OF, DOCUMENTS, KINDS, PEOPLE, context, make_pipe, person, text, upload

from readers import default_reader
from rag_shared.policy_settings.upload_review_permissions import UploadReviewPermissions
from rag_shared.workflow_policy import capabilities_for

WHO = {**PEOPLE, "company_admin": person("COMPANY_ADMIN", "COMMON"), "emp_hr": person("EMPLOYEE", "HR"), "emp_lgl": person("EMPLOYEE", "LGL")}
FILES = {"md": "# 본문\n\n글.\n".encode(), "docx": docx("글."), "hwpx": hwpx("글."), "pdf": b"%PDF-1.7\n%%EOF\n"}
NO_RULE, OTHER_DEPT = (403, "role_required"), (403, "dept_forbidden")


def told(line: list) -> str | tuple:
    """`upload` 의 한 줄에서: 올렸으면 어디로, 막혔으면 상태와 감사의 까닭."""
    return ("검수" if line[4][0][0] else "게시") if line[0] == 202 else (line[0], *line[3])


async def new_document(app, owner: str, kind: str, level: str = "C") -> str | tuple:
    """네 형식을 모두 올려 봄. 답은 형식과 상관없이 하나여야 함."""
    values = {"mode": "new", "title": "규칙 시험", "source_tier": "1", "doc_type": kind, "dept_owner": owner, "allowed_depts": ",".join(DEPTS_OF[level]),
              "security_level": level, "effective_from": "2026-12-01"}
    [answer] = {told(await upload(app, f"a.{form}", data, values)) for form, data in FILES.items()}
    return answer


async def new_version(app, doc_id: str, kind: str | None = None) -> str | tuple:
    doc = DOCUMENTS[doc_id]
    data = text(doc_id, kind or doc.doc_type, doc.dept_owner, list(doc.allowed_depts), doc.security_level)
    return told(await upload(app, "a.md", data, {"mode": "new_version", "doc_id": doc_id}))


@pytest.mark.parametrize(("name", "want"), {
    "검수는 법무팀 직원이": {("emp_lgl", "LGL", "ojt_guide"): "검수", ("emp_lgl", "FIN", "ojt_guide"): OTHER_DEPT, ("admin", "HR", "official_policy"): "게시"},
    "전사 관리자는 C · D급만 검수": {("admin", "HR", "official_policy"): "게시", ("fin", "FIN", "official_policy"): "검수"},
    "OJT 는 모든 직원이, 사규는 인사팀만": {("emp", "HR", "ojt_guide"): "검수", ("emp", "HR", "official_policy"): NO_RULE, ("emp", "FIN", "official_policy"): NO_RULE,
                                     ("emp_hr", "HR", "official_policy"): "검수", ("emp_hr", "FIN", "official_policy"): OTHER_DEPT},
    "나: 서식 · OJT 는 바로 게시": {("fin", "FIN", "ojt_guide"): "게시", ("fin", "FIN", "official_policy"): "검수", ("emp", "FIN", "standard_template"): "게시",
                              ("emp", "FIN", "benchmark_reference"): "검수", ("emp", "HR", "ojt_guide"): OTHER_DEPT},
    "다: 모두 검수, 지정 검수자만": {("admin", "HR", "ojt_guide"): "검수", ("fin", "FIN", "ojt_guide"): "검수", ("fin", "FIN", "official_policy"): NO_RULE},
    "라: 부서 관리자의 검수를 끔": {("fin", "FIN", "official_policy", "A"): "게시", ("fin", "FIN", "ojt_guide"): "게시", ("fin", "HR", "ojt_guide"): OTHER_DEPT, ("emp", "FIN", "ojt_guide"): "검수"},
    "마: 전사 관리자의 검수도 켬": {("company_admin", "HR", "official_policy", "A"): "검수", ("company_admin", "FIN", "ojt_guide"): "검수", ("admin", "HR", "ojt_guide"): "게시"},
    "기본값": {("company_admin", "HR", "official_policy", "A"): "게시", ("admin", "HR", "official_policy", "A"): "검수", ("admin", "HR", "ojt_guide"): "검수", ("fin", "FIN", "official_policy"): "검수", ("emp", "FIN", "ojt_guide"): "검수"},
}.items())
def test_each_company_uploads_by_its_own_rules(name, want):
    policy = UploadReviewPermissions.model_validate(COMPANIES[name])

    async def run():
        return {asked: await new_document(make_pipe(WHO[asked[0]], policy), *asked[1:]) for asked in want}
    assert asyncio.run(run()) == want


@pytest.mark.parametrize("name", [*(name for name in COMPANIES if "전사 관리자의 검수" not in name), "규칙 없음"])
def test_the_company_administrator_publishes_in_every_company_that_does_not_ban_it(name):
    """전사 관리자는 규칙과 상관없음. 화면에도 바로 게시로 보임."""
    policy = UploadReviewPermissions.model_validate(COMPANIES.get(name) or {"rules": [], "deny": [], "block_overwrite_pending_review": True})
    company_admin = person("COMPANY_ADMIN", "COMMON")

    async def run():
        assert await new_document(make_pipe(company_admin, policy), "FIN", "official_policy", "A") == "게시"
        seen = await context(company_admin, policy)
        assert (seen["can_upload"], seen["always_requires_review"]) == (True, False)
    asyncio.run(run())
    [row] = capabilities_for(policy, default_reader(company_admin))["upload_rules"]
    assert "formats" not in row and {"publish_new", "publish_version"} <= {*row["actions"]}


def test_a_ban_turns_the_review_of_anybody_on_and_the_screen_says_so():
    """금지가 규칙을 이김: 전사 관리자도, 규칙이 바로 게시를 연 시스템 관리자도. 새 문서만 금지하면 새 판은 그대로 바로 게시."""
    async def run():
        for who in ("company_admin", "admin"):
            for denied, want in ((DIRECT, ("검수", "검수")), (["publish_new"], ("검수", "게시")), (["publish_version"], ("게시", "검수"))):
                ban = NO_DIRECT | {"who": {"roles": [WHO[who].role]}, "actions": denied}
                policy = UploadReviewPermissions.model_validate(company(ADMIN, deny=[ban]))
                app = make_pipe(WHO[who], policy)
                assert (await new_document(app, "FIN", "ojt_guide"), await new_version(app, "IT-FIN-001")) == want, (who, denied)
                seen = await context(WHO[who], policy)
                [row] = capabilities_for(policy, default_reader(WHO[who]))["upload_rules"]
                assert {*DIRECT} & {*row["actions"]} == {*DIRECT} - {*denied} and {"upload_new", "upload_version"} <= {*row["actions"]}
                assert (seen["always_requires_review"], seen["auto_publish_doc_types"] == []) == (denied == DIRECT, denied == DIRECT)
                assert seen["can_self_approve"] is True
    asyncio.run(run())


@pytest.mark.parametrize("name", COMPANIES)
def test_the_intake_answers_what_the_screen_was_told(name):
    """사람마다 화면이 받는 `upload_rules` 만으로 낸 답 = 접수의 답(새 문서와, 볼 수 있는 문서의 새 판)."""
    policy, seen = UploadReviewPermissions.model_validate(COMPANIES[name]), set()

    async def ask(actor):
        app, rows = make_pipe(actor, policy), capabilities_for(policy, default_reader(actor))["upload_rules"]
        for owner, kind, level in ((o, k, x) for o in ("FIN", "HR") for k in KINDS for x in "ABCD"):
            got = await new_document(app, owner, kind, level)
            opened, direct = (read_by_hand(rows, action, owner, kind, level) for action in ("upload_new", "publish_new"))
            assert (got in ("검수", "게시"), got == "게시") == (opened, opened and direct), (owner, kind, level, got)
            seen.add(got if isinstance(got, str) else got[0])
        for doc_id, doc, kind in ((i, d, k) for i, d in DOCUMENTS.items() for k in KINDS[:2]):
            got = await new_version(app, doc_id, kind)
            if got[0] == 404:  # 볼 수 없는 문서
                continue
            asked = ["upload_version", *(["change_doc_type"] if kind != doc.doc_type else [])]
            opened = all(read_by_hand(rows, action, doc.dept_owner, t, doc.security_level) for action in asked for t in (doc.doc_type, kind))
            assert (got in ("검수", "게시") or got[0] == 409) == opened, (doc_id, kind, got)

    async def run():
        for actor in WHO.values():
            if actor.status == "ACTIVE":
                await ask(actor)
    asyncio.run(run())
    assert {"검수", 403} <= seen


def test_turning_a_published_policy_into_an_ojt_goes_to_review_and_waits_behind_the_pending_one():
    """OJT 만 바로 게시하는 회사(옛 설정으로 저장). 게시 중인 사규를 OJT 로 바꾸며 올리면 검수로 가고, 검수를 기다리는 판이 이미 있으면 409."""
    raw = DEFAULT_WORKFLOW_POLICY.model_dump(mode="json")
    raw["upload"]["allow_doc_type_change_roles"] = ["ADMIN", "DEPT_MANAGER"]
    raw["upload"]["roles"]["DEPT_MANAGER"] |= {"auto_publish_doc_types": ["ojt_guide"], "auto_publish_security_levels": ["B", "C"], "auto_publish_modes": ["new", "new_version"]}
    app = make_pipe(PEOPLE["fin"], read_old(raw))

    async def run():
        assert await new_document(app, "FIN", "ojt_guide") == "게시"
        assert await new_version(app, "IT-FIN-002") == "게시"  # OJT 그대로면 대기 판이 있어도 바로 게시
        assert await new_version(app, "IT-FIN-001", "ojt_guide") == "검수"
        assert await new_version(app, "IT-FIN-006", "ojt_guide") == (409,)
    asyncio.run(run())


def test_a_person_with_no_upload_rule_is_stopped_at_the_door():
    """본문을 읽기 전에 막으므로 틀린 머리말을 보내도 422 가 아니라 403 이고, 감사에는 문서 · 방식이 없음."""
    async def run():
        app = make_pipe(WHO["emp"], UploadReviewPermissions.model_validate({"rules": [], "deny": [], "block_overwrite_pending_review": True}))
        got = await upload(app, "a.md", b"---\ntitle: [\n---\n", {"mode": "new"})
        assert (got[0], got[1], got[3]) == (403, "ROLE_REQUIRED", ["role_required"])
        [denied] = app.state.intake.denied
        assert (denied["doc_id"], denied["mode"], denied["via"]) == (None, None, "upload")
    asyncio.run(run())


@pytest.mark.parametrize("form", [{"mode": "new"}, {"mode": "new_version", "doc_id": "IT-FIN-001"}])
def test_an_empty_list_for_the_grade_is_refused_instead_of_guessed(form):
    async def run():
        data = text(form.get("doc_id", "IT-FIN-900"), "official_policy", "FIN", ["ALL_EMP"], "C").replace(b"security_level: C", b"security_level: []")
        app = make_pipe(WHO["admin"], None)
        got = await upload(app, "a.md", data, form)
        assert (got[0], got[1], got[3], got[4]) == (422, "VALIDATION_FAILED", [], [])
    asyncio.run(run())


def test_no_rule_opens_a_grade_a_document_of_others_to_a_new_version():
    """무작위 규칙: 소속 밖 A급의 새 판은 전사 관리자도 못 올리고, 답은 없는 문서와 같으며, 감사는 꼭 한 줄."""
    rnd, hidden = random.Random(7), 0
    active = [actor for actor in WHO.values() if actor.status == "ACTIVE" and actor.role != "COMPANY_ADMIN"]

    async def outside_a(actor, policy, doc_id: str) -> bool:
        """새 판을 올릴 규칙이 있는 사람이었는지."""
        app, doc = make_pipe(actor, policy), DOCUMENTS[doc_id]
        got = await upload(app, "a.md", text(doc_id, rnd.choice(KINDS), doc.dept_owner, list(doc.allowed_depts), "A"), {"mode": "new_version", "doc_id": doc_id})
        none = await upload(app, "a.md", text("IT-FIN-999", "ojt_guide", "FIN", ["FIN"], "A"), {"mode": "new_version", "doc_id": "IT-FIN-999"})
        can = any("upload_version" in rule.actions and actor.role in rule.who.roles and (rule.who.depts == ("*",) or actor.dept_code in rule.who.depts) for rule in policy.rules)
        assert (got[0], got[3], got[4]) == ((404, ["grade_a_denied"], []) if can else (403, ["role_required"], []))
        assert got[:3] == none[:3]
        return can

    async def run():
        return sum([await outside_a(actor, new_setting(rnd), doc_id) for actor in rnd.choices(active, k=150)
                    for doc_id, reader in (("IT-FIN-003", "FIN"), ("IT-FIN-004", "HR")) if reader not in {actor.dept_code, *actor.extra_depts}])
    hidden = asyncio.run(run())
    assert hidden > 30
