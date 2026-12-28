"""올리기 · 검수 규칙(`upload_review_permissions`)의 시험 자료: 회사마다 다르게 조립한 예(기본값에서 바뀌는 줄만 적음)와 무작위 규칙."""
from uuid import UUID

from rag_shared.policy_settings.upload_review_permissions import DEFAULT_UPLOAD_REVIEW_PERMISSIONS, NEEDS, UploadReviewPermissions
from rag_shared.upload_formats import FORMATS

PICKED = str(UUID(int=2097))  # 지정 검수자(`test_document_rules_before.PICKED`)
UPLOADS, REVIEWS, DIRECT = ["upload_new", "upload_version"], ["approve", "reject"], ["publish_new", "publish_version"]
EVERY, STAFF = ["ADMIN", "DEPT_MANAGER", "EMPLOYEE", "NEW_HIRE"], ["DEPT_MANAGER", "EMPLOYEE", "NEW_HIRE"]


def rule(roles: list[str], scope, actions: list[str], who: dict | None = None, **what) -> dict:
    return {"who": {"roles": roles, **(who or {})}, "scope": scope, "actions": actions, **what}


NOT_POLICY = {"doc_types": ["ojt_guide", "standard_template", "benchmark_reference"], "security_levels": ["B", "C"]}
ADMIN_WORK = rule(["ADMIN"], "all", [*UPLOADS, "change_doc_type", *REVIEWS])  # 바로 게시와 검수는 한 줄에 못 적음
ADMIN_DIRECT = rule(["ADMIN"], "all", [*UPLOADS, *DIRECT], formats=["md"])
ADMIN = (ADMIN_WORK, ADMIN_DIRECT)
MANAGER = rule(["DEPT_MANAGER"], "own_dept", [*UPLOADS, *REVIEWS])
WORKERS = rule(["EMPLOYEE", "NEW_HIRE"], "own_dept", UPLOADS, **NOT_POLICY)


def company(*rules: dict, no_self=STAFF) -> dict:
    raw = {"rules": list(rules), "deny": [{"who": {"roles": no_self}, "actions": ["approve"], "when": "uploaded_by_me"}], "block_overwrite_pending_review": True}
    return UploadReviewPermissions.model_validate(raw).model_dump(mode="json")


COMPANIES = {
    "검수는 법무팀 직원이": company(*ADMIN, rule(["DEPT_MANAGER"], "own_dept", UPLOADS), WORKERS, rule(["EMPLOYEE"], "all", REVIEWS, {"depts": ["LGL"]})),
    "전사 관리자는 C · D급만 검수": company(
        rule(["ADMIN"], "all", [*UPLOADS, "change_doc_type", *DIRECT], formats=["md"]), rule(["ADMIN"], "all", REVIEWS, security_levels=["C", "D"]), MANAGER, WORKERS),
    "OJT 는 모든 직원이, 사규는 인사팀만": company(
        *ADMIN, rule(["DEPT_MANAGER"], "own_dept", REVIEWS), rule(STAFF, "all", UPLOADS, doc_types=["ojt_guide"], security_levels=["B", "C"]),
        rule(["DEPT_MANAGER", "EMPLOYEE"], "own_dept", UPLOADS, {"depts": ["HR"]}, doc_types=["official_policy"])),
    "나: 서식 · OJT 는 바로 게시": company(
        *ADMIN, MANAGER, WORKERS, rule(STAFF, "own_dept", [*UPLOADS, *DIRECT], formats=["md"], doc_types=["ojt_guide", "standard_template"], security_levels=["B", "C"])),
    "다: 모두 검수, 지정 검수자만": company(
        rule(["ADMIN"], "all", [*UPLOADS, "change_doc_type"]), rule(STAFF, "own_dept", UPLOADS, **NOT_POLICY), rule(EVERY, ["FIN", "LGL"], REVIEWS, {"users": [PICKED]}), no_self=EVERY),
    "라: 부서 관리자는 PDF 까지 바로 게시": company(
        *ADMIN, MANAGER, WORKERS, rule(["DEPT_MANAGER"], "own_dept", [*UPLOADS, *DIRECT], formats=["md", "pdf"], security_levels=["B", "C"])),
    "마: 전산은 Markdown 만 바로 게시, 직원은 Word 만 올림": company(*ADMIN, MANAGER, rule(["EMPLOYEE"], "own_dept", UPLOADS, formats=["docx"], **NOT_POLICY)),
    "기본값": DEFAULT_UPLOAD_REVIEW_PERMISSIONS.model_dump(mode="json"),
}

# 게시된 문서가 있어야 하는 시험의 설정: 시스템 관리자가 Markdown 을 바로 게시하는 회사(기본값은 검수)
ADMIN_PUBLISHES = UploadReviewPermissions.model_validate(company(*ADMIN, MANAGER, WORKERS))

KINDS = ("official_policy", "ojt_guide", "standard_template", "benchmark_reference")
ACTIONS = ("upload_new", "upload_version", "change_doc_type", "publish_new", "publish_version", "approve", "reject")


def some(rnd, values, low=0) -> list:
    return rnd.sample(values, rnd.randint(low, len(values)))


def new_setting(rnd) -> UploadReviewPermissions:
    def one():
        actions = some(rnd, ACTIONS, 1)
        if {*DIRECT} & {*actions} and {*REVIEWS} & {*actions}:  # 한 줄에 못 적는 짝
            dropped = rnd.choice([DIRECT, REVIEWS])
            actions = [a for a in actions if a not in dropped]
        actions += sorted({NEEDS[a] for a in actions if a in NEEDS} - set(actions))
        written = {*DIRECT} & {*actions} or not {*REVIEWS} & {*actions} and rnd.random() < 0.5
        return {**({"formats": some(rnd, tuple(FORMATS), 1)} if written else {}), "who": {"roles": some(rnd, EVERY, 1), "depts": rnd.choice([["*"], ["*"], ["HR"], ["FIN", "LGL"]])}, "actions": actions,
                "scope": rnd.choice(["all", "own_dept", ["FIN"], ["HR", "LGL"]]), "doc_types": some(rnd, KINDS, 1), "security_levels": some(rnd, "ABCD", 1)}
    return UploadReviewPermissions.model_validate({
        "rules": [one() for _ in range(rnd.randint(0, 4))], "block_overwrite_pending_review": rnd.random() < 0.5,
        "deny": [{"who": {"roles": some(rnd, EVERY, 1)}, "actions": some(rnd, ("approve", "reject"), 1), "when": "uploaded_by_me"} for _ in range(rnd.randint(0, 2))]})


def read_by_hand(rows: list[dict], action: str, owner: str, kind: str, level: str, form: str) -> bool:
    """화면이 하듯 `upload_rules` 만 읽음."""
    return any(action in row["actions"] and (row["dept_owners"] == ["*"] or owner in row["dept_owners"]) and kind in row["doc_types"] and level in row["security_levels"]
               and form in row["formats"]
               for row in rows)


def sees(ctx, level: str, depts) -> bool:
    """이 사람이 볼 수 있는 문서인지 손으로 다시 셈(앱의 함수를 쓰지 않음, 표는 `permission_table`)."""
    own = {ctx.dept_code, *ctx.extra_depts} & set(depts)
    if level == "A":
        return bool(own) and ctx.role in ("ADMIN", "DEPT_MANAGER")
    return bool(own) or ctx.role == "ADMIN" or bool({"PUBLIC", "ALL_EMP"} & set(depts))
