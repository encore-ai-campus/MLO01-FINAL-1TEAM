"""올리기 · 검수 규칙(`upload_review_permissions`)의 시험 자료: 회사마다 다르게 조립한 예(기본값에서 바뀌는 줄만 적음)와 무작위 규칙."""
from uuid import UUID

from rag_shared.policy_settings.upload_review_permissions import DEFAULT_UPLOAD_REVIEW_PERMISSIONS, NEEDS, UploadReviewPermissions

PICKED = str(UUID(int=2097))  # 지정 검수자(`test_document_rules_before.PICKED`)
UPLOADS, REVIEWS, DIRECT = ["upload_new", "upload_version"], ["approve", "reject"], ["publish_new", "publish_version"]
EVERY, STAFF = ["ADMIN", "DEPT_MANAGER", "EMPLOYEE", "NEW_HIRE"], ["DEPT_MANAGER", "EMPLOYEE", "NEW_HIRE"]


def rule(roles: list[str], scope, actions: list[str], who: dict | None = None, **what) -> dict:
    return {"who": {"roles": roles, **(who or {})}, "scope": scope, "actions": actions, **what}


NOT_POLICY = {"doc_types": ["ojt_guide", "standard_template", "benchmark_reference"], "security_levels": ["B", "C"]}
ADMIN = rule(["ADMIN"], "all", [*UPLOADS, "change_doc_type", *DIRECT, *REVIEWS])
MANAGER = rule(["DEPT_MANAGER"], "own_dept", [*UPLOADS, *REVIEWS])
WORKERS = rule(["EMPLOYEE", "NEW_HIRE"], "own_dept", UPLOADS, **NOT_POLICY)


NO_DIRECT = {"who": {"roles": ["COMPANY_ADMIN"]}, "actions": DIRECT, "when": "uploaded_by_me"}  # 전사 관리자의 검수를 켬


def company(*rules: dict, no_self=STAFF, deny=()) -> dict:
    raw = {"rules": list(rules), "deny": [{"who": {"roles": no_self}, "actions": ["approve"], "when": "uploaded_by_me"}, *deny], "block_overwrite_pending_review": True}
    return UploadReviewPermissions.model_validate(raw).model_dump(mode="json")


COMPANIES = {
    "검수는 법무팀 직원이": company(ADMIN, rule(["DEPT_MANAGER"], "own_dept", UPLOADS), WORKERS, rule(["EMPLOYEE"], "all", REVIEWS, {"depts": ["LGL"]})),
    "전사 관리자는 C · D급만 검수": company(rule(["ADMIN"], "all", [*UPLOADS, "change_doc_type", *DIRECT]), rule(["ADMIN"], "all", REVIEWS, security_levels=["C", "D"]), MANAGER, WORKERS),
    "OJT 는 모든 직원이, 사규는 인사팀만": company(
        ADMIN, rule(["DEPT_MANAGER"], "own_dept", REVIEWS), rule(STAFF, "all", UPLOADS, doc_types=["ojt_guide"], security_levels=["B", "C"]),
        rule(["DEPT_MANAGER", "EMPLOYEE"], "own_dept", UPLOADS, {"depts": ["HR"]}, doc_types=["official_policy"])),
    "나: 서식 · OJT 는 바로 게시": company(
        ADMIN, MANAGER, WORKERS, rule(STAFF, "own_dept", [*UPLOADS, *DIRECT], doc_types=["ojt_guide", "standard_template"], security_levels=["B", "C"])),
    "다: 모두 검수, 지정 검수자만": company(
        rule(["ADMIN"], "all", [*UPLOADS, "change_doc_type"]), rule(STAFF, "own_dept", UPLOADS, **NOT_POLICY), rule(EVERY, ["FIN", "LGL"], REVIEWS, {"users": [PICKED]}), no_self=EVERY),
    "라: 부서 관리자의 검수를 끔": company(ADMIN, rule(["DEPT_MANAGER"], "own_dept", [*UPLOADS, *DIRECT, *REVIEWS]), WORKERS),
    "마: 전사 관리자의 검수도 켬": company(ADMIN, MANAGER, WORKERS, deny=[NO_DIRECT]),
    "기본값": DEFAULT_UPLOAD_REVIEW_PERMISSIONS.model_dump(mode="json"),
}

# 게시된 문서가 있어야 하는 시험의 설정: 시스템 관리자의 검수를 끈 회사(기본값은 켜짐)
ADMIN_PUBLISHES = UploadReviewPermissions.model_validate(company(ADMIN, MANAGER, WORKERS))
# 접수를 거치지 않고 부서 관리자의 이름으로 바로 게시하는(종류도 바꾸는) 시험의 설정. 워커가 게시 직전에 그 사람의 검수를 다시 봄
MANAGER_PUBLISHES = UploadReviewPermissions.model_validate(company(ADMIN, rule(["DEPT_MANAGER"], "own_dept", ADMIN["actions"]), WORKERS))

KINDS = ("official_policy", "ojt_guide", "standard_template", "benchmark_reference")
ACTIONS = ("upload_new", "upload_version", "change_doc_type", "publish_new", "publish_version", "approve", "reject")


def some(rnd, values, low=0) -> list:
    return rnd.sample(values, rnd.randint(low, len(values)))


def new_setting(rnd) -> UploadReviewPermissions:
    def one():
        actions = some(rnd, ACTIONS, 1)
        actions += sorted({NEEDS[a] for a in actions if a in NEEDS} - set(actions))
        return {"who": {"roles": some(rnd, EVERY, 1), "depts": rnd.choice([["*"], ["*"], ["HR"], ["FIN", "LGL"]])}, "actions": actions,
                "scope": rnd.choice(["all", "own_dept", ["FIN"], ["HR", "LGL"]]), "doc_types": some(rnd, KINDS, 1), "security_levels": some(rnd, "ABCD", 1)}
    return UploadReviewPermissions.model_validate({
        "rules": [one() for _ in range(rnd.randint(0, 4))], "block_overwrite_pending_review": rnd.random() < 0.5,
        "deny": [{"who": {"roles": some(rnd, [*EVERY, "COMPANY_ADMIN"], 1)}, "actions": some(rnd, (*DIRECT, *REVIEWS), 1), "when": "uploaded_by_me"} for _ in range(rnd.randint(0, 2))]})


def read_by_hand(rows: list[dict], action: str, owner: str, kind: str, level: str) -> bool:
    """화면이 하듯 `upload_rules` 만 읽음."""
    return any(action in row["actions"] and (row["dept_owners"] == ["*"] or owner in row["dept_owners"]) and kind in row["doc_types"] and level in row["security_levels"]
               for row in rows)


def sees(ctx, level: str, depts) -> bool:
    """이 사람이 볼 수 있는 문서인지 손으로 다시 셈(앱의 함수를 쓰지 않음, 표는 `permission_table`)."""
    if ctx.role == "COMPANY_ADMIN":
        return True
    own = {ctx.dept_code, *ctx.extra_depts} & set(depts)
    if level == "A":
        return bool(own) and ctx.role in ("ADMIN", "DEPT_MANAGER")
    return bool(own) or bool({"PUBLIC", "ALL_EMP"} & set(depts))
