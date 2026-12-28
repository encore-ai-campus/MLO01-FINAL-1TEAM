"""회사가 옛 모양으로 저장해 둔 설정을 바꿔 읽은 답이, 규칙 하나로 모으기 전의 답(`old_workflow_policy`)과 같은지: 무작위 설정과 요청.

다른 것은 모두 닫히는 쪽이고 까닭이 정해져 있다. 그 밖의 다름은 '모름'으로 세어 실패한다.
"""
import itertools
import random
from collections import Counter
from dataclasses import asdict
from uuid import UUID

import old_workflow_policy as old
import pytest
from company_rules import KINDS, some
from test_protection import person

from readers import default_reader
from rag_pipeline import ingestion
from rag_pipeline.document_lookup import DocInfo
from rag_shared.errors import ApiError
from rag_shared.policy.permission import UPLOADS, Action, granted, permitted
from rag_shared.policy.document_view import blocks, can_view
from rag_shared.policy.protection import Gate
from rag_shared.policy_settings.document_workflow_policy import DocumentWorkflowPolicy
from rag_shared.policy_settings.upload_review_permissions import DEFAULT_UPLOAD_REVIEW_PERMISSIONS, UploadReviewPermissions, from_workflow_policy
from rag_shared.workflow_policy import PendingVersion, can_open_review, capabilities_for, evaluate_review, evaluate_upload

ROLES = ("ADMIN", "DEPT_MANAGER", "EMPLOYEE", "NEW_HIRE")
U1, U2 = UUID(int=1), UUID(int=2)
ACCESS = (("A", ("HR",)), ("A", ("FIN", "HR")), ("B", ("HR",)), ("B", ("FIN",)), ("C", ("ALL_EMP",)), ("D", ("PUBLIC",)))
PEOPLE = [person(role, dept, extra).model_copy(update={"user_id": uid}) for role in ROLES
          for dept, extra in (("HR", ()), ("FIN", ()), ("HR", ("FIN",)), ("COMMON", ()), (None, ("HR",))) for uid in (U1, U2)]
PEOPLE += [person(role, "HR", status="PENDING") for role in ROLES]
DOCS = [DocInfo(owner, depts, level, kind, waiting) for owner, kind, (level, depts), waiting in itertools.product(("HR", "FIN"), KINDS, ACCESS, (False, True))]


def old_setting(rnd) -> DocumentWorkflowPolicy:
    def upload():
        kinds, levels, modes = some(rnd, KINDS, rnd.random() > 0.05), some(rnd, "ABCD", rnd.random() > 0.05), some(rnd, tuple(UPLOADS), rnd.random() > 0.05)
        if rnd.random() < 0.15:  # 끄면서 목록은 남겨 둔 역할도
            return {"enabled": False, "allowed_doc_types": kinds, "allowed_security_levels": levels, "allowed_modes": modes}
        return {"enabled": True, "allowed_doc_types": kinds, "allowed_security_levels": levels, "allowed_modes": modes,
                "auto_publish_doc_types": some(rnd, kinds), "auto_publish_security_levels": some(rnd, levels), "auto_publish_modes": some(rnd, modes)}

    def review():
        yes, no = rnd.choice([(True, True), (True, False), (False, True)])
        return {"doc_types": some(rnd, KINDS, 1), "can_approve": yes, "can_reject": no}
    depts = (["*"], ["HR"], ["FIN", "LGL"], ["all", "HR"], ["own_dept"])
    return DocumentWorkflowPolicy.model_validate({
        "upload": {"non_admin_own_dept_only": rnd.random() < 0.6, "allow_doc_type_change_roles": some(rnd, ROLES),
                   "block_overwrite_pending_review": rnd.random() < 0.6, "roles": {role: upload() for role in ROLES}},
        "review": {"block_self_approval_roles": some(rnd, ROLES), "block_self_reject_roles": some(rnd, ROLES),
                   "roles": {role: {"scope": rnd.choice(["all", "own_dept"]), **review()} for role in some(rnd, ROLES)},
                   "designated_reviewers": [{"user_id": str(rnd.choice([U1, U2])), "dept_codes": rnd.choice(depts), **review()} for _ in range(rnd.randint(0, 2))]}})


def answered(entered: bool, check) -> tuple:
    """입구부터 접수의 판정까지. 202 는 접수에 적는 것까지, 거부는 상태와 감사의 까닭."""
    if not entered:
        return 403, "role_required"
    try:
        return 202, *check()
    except ApiError as e:
        return e.http_status, getattr(e, "reason", None)


def a_case(rnd) -> tuple:
    """대개는 소관 · 열람 값이 문서와 같은 새 판이거나 새 문서."""
    mode, existing, (level, depts) = rnd.choice(tuple(UPLOADS)), rnd.choice([None, *DOCS]), rnd.choice(ACCESS)
    meta = {"dept_owner": rnd.choice(("HR", "FIN")), "doc_type": rnd.choice(KINDS), "allowed_depts": list(depts), "security_level": rnd.choice((level, None))}
    if existing and mode == "new_version" and rnd.random() < 0.7:
        meta |= {"dept_owner": existing.dept_owner, "allowed_depts": list(existing.allowed_depts), "security_level": rnd.choice((existing.security_level, None))}
    return rnd.choice(PEOPLE), mode, meta, existing, rnd.choice(("md", "md", "pdf"))


def upload_answers(before: DocumentWorkflowPolicy, now: UploadReviewPermissions, case: tuple) -> tuple[tuple, tuple]:
    ctx, mode, meta, existing, form = case
    return (answered(old.can_use_upload_mode(before, ctx, mode), lambda: old.check_access(ctx, mode, meta, existing, before, form, ("pdf",))),
            answered(permitted(granted(default_reader(ctx), now.rules), UPLOADS[mode]), lambda: ingestion._check_access(default_reader(ctx), mode, meta, existing, now, form)))


def empty(before: DocumentWorkflowPolicy, role: str) -> bool:
    rule = before.upload.roles[role]
    return rule.enabled and not (rule.allowed_doc_types and rule.allowed_security_levels and rule.allowed_modes)


def why_upload_differs(before: DocumentWorkflowPolicy, case: tuple, a: tuple, b: tuple) -> str:
    ctx, _, meta, existing, _ = case
    if empty(before, ctx.role) and b == (403, "role_required") and a[0] in (403, 404, 409, 422):
        return "올릴 수 있는 것이 없는 역할은 입구에서 403"
    if existing and meta["doc_type"] != existing.doc_type and a[:2] == (202, False) and (b[0] == 409 or b[:2] == (202, True)):
        return "종류를 바꾸며 바로 게시하던 것은 검수로"
    return "모름"


def test_uploads_under_an_old_setting():
    rnd, why, answers = random.Random(1), Counter(), Counter()
    settings = [(old.DEFAULT_WORKFLOW_POLICY, DEFAULT_UPLOAD_REVIEW_PERMISSIONS, 20_000), *((s, from_workflow_policy(s), 300) for s in (old_setting(rnd) for _ in range(200)))]
    for before, now, count in settings:
        for _ in range(count):
            case = a_case(rnd)
            a, b = upload_answers(before, now, case)
            answers[a[0]] += 1
            if a != b:
                why[why_upload_differs(before, case, a, b) if before is not old.DEFAULT_WORKFLOW_POLICY else "기본 설정이 다름"] += 1
    assert set(why) == {"올릴 수 있는 것이 없는 역할은 입구에서 403", "종류를 바꾸며 바로 게시하던 것은 검수로"}, why
    assert min(answers[status] for status in (202, 403, 404, 409, 422)) > 300, answers


def test_the_refusal_without_the_visibility_check_before_it():
    """판정 함수만 부르면(접수 앱은 그 앞에서 볼 수 있는지를 봄) 옛 답과 다른 까닭은 하나: 볼 수 없는 문서는 숨길 문서라고 알림."""
    rnd, why = random.Random(4), Counter()
    for before in (old_setting(rnd) for _ in range(150)):
        now = from_workflow_policy(before)
        for _ in range(100):
            ctx, doc, kind = rnd.choice(PEOPLE), rnd.choice(DOCS), rnd.choice(KINDS)
            a = old.evaluate_upload(before, ctx, mode="new_version", doc_type=kind, sec_level=doc.security_level, dept_owner=doc.dept_owner, existing_dept_owner=doc.dept_owner,
                                    existing_doc_type=doc.doc_type, existing_has_pending_review=doc.has_pending_review, existing_sec_level=doc.security_level)
            b = evaluate_upload(now, granted(default_reader(ctx), now.rules), "md", asdict(doc) | {"doc_type": kind}, asdict(doc))
            hidden = not can_view(default_reader(ctx).view, asdict(doc))
            assert b.hidden == hidden and not b.format_only  # 옛 설정에는 형식을 가리는 올리기가 없음
            if a.audit_reason != b.refused:
                why["숨길 문서" if hidden else "모름"] += 1
    assert set(why) == {"숨길 문서"}, why


def review_differs(before, now, rnd) -> list[str]:
    """한 사람과 한 문서에서 승인 · 반려 · 변경점의 답이 다른 까닭."""
    ctx, found, by, waiting = rnd.choice(PEOPLE), rnd.choice(DOCS), rnd.choice([U1, U2, None]), rnd.choice([None, *KINDS])
    if blocks(Gate.REVIEW, default_reader(ctx), asdict(found)):
        return []  # 이 판정 앞에서 404
    doc = {"dept_owner": found.dept_owner, "doc_type": found.doc_type, "security_level": found.security_level, "allowed_depts": found.allowed_depts}
    g, pending = granted(default_reader(ctx), now.review_rules), PendingVersion(waiting or found.doc_type, rnd.choice("ABCD"), by)
    ask = {"pending_doc_type": waiting, "uploaded_by": by}
    out = []
    for action in (Action.APPROVE, Action.REJECT):
        a = old.evaluate_review(before, ctx, doc, **ask, action=action.value)
        out += ["모름"] if (a.message or None) != evaluate_review(now, g, action, doc, pending) else []
    a, b = old.evaluate_review(before, ctx, doc, **ask, action="view").allowed, can_open_review(g, doc, pending)
    if a != b:
        out.append("승인은 지금 종류만, 반려는 대기 종류만: 변경점도 닫힘" if a and doc["doc_type"] != pending.doc_type else "모름")
    return out


@pytest.mark.parametrize("default", [True, False])
def test_reviews_under_an_old_setting(default):
    rnd, why = random.Random(2), Counter()
    settings = [old.DEFAULT_WORKFLOW_POLICY] if default else [old_setting(rnd) for _ in range(200)]
    for before in settings:
        now = DEFAULT_UPLOAD_REVIEW_PERMISSIONS if default else from_workflow_policy(before)
        for _ in range(8000 if default else 150):
            why.update(review_differs(before, now, rnd))
    assert set(why) == (set() if default else {"승인은 지금 종류만, 반려는 대기 종류만: 변경점도 닫힘"}), why


def a_blank_dept(before: DocumentWorkflowPolicy, ctx) -> bool:
    return ctx.dept_code is None and ctx.role != "ADMIN" and before.upload.non_admin_own_dept_only


def why_screen_differs(before: DocumentWorkflowPolicy, ctx, seen: dict, key: str) -> str:
    named = old.designated_rules_for(before, ctx.user_id)
    if key in ("can_review", "can_self_approve") and ctx.role not in before.review.roles and named and all(set(rule.dept_codes) <= {"all", "own_dept"} for rule in named):
        return "부서가 아닌 말만 적힌 지정 검수자: 빈 검수 화면 대신 403"
    if a_blank_dept(before, ctx) and key in ("can_upload", "allowed_doc_types", "allowed_security_levels", "allowed_modes", "auto_publish_doc_types", "always_requires_review"):
        return "주 부서가 비어 자기 부서까지인 규칙이 안 닿음"
    unheard = empty(before, ctx.role) or (key == "own_dept_only" and not seen["can_upload"]) or (key == "auto_publish_doc_types" and seen["always_requires_review"])
    return "듣지 않던 값이 화면에서 사라짐" if unheard or key == "is_designated_reviewer" else f"모름 {key}"


def test_the_screen_under_an_old_setting():
    for ctx in PEOPLE:  # 기본 설정은 차례까지 같음. 주 부서가 비어 자기 부서까지인 규칙이 안 닿는 사람만 올릴 수 없음으로
        a, b = old.capabilities_for(old.DEFAULT_WORKFLOW_POLICY, ctx), capabilities_for(DEFAULT_UPLOAD_REVIEW_PERMISSIONS, default_reader(ctx))
        assert b.pop("upload_rules") or not b["can_upload"]
        assert a == b or (ctx.dept_code is None and ctx.role != "ADMIN" and a["can_upload"] and not b["can_upload"])
    rnd, why = random.Random(3), Counter()
    for before in (old_setting(rnd) for _ in range(200)):
        now = from_workflow_policy(before)
        for ctx in PEOPLE:
            a, b = old.capabilities_for(before, ctx), capabilities_for(now, default_reader(ctx))
            why.update(why_screen_differs(before, ctx, a, key) for key in a
                       if (set(a[key]) != set(b[key]) if isinstance(a[key], list) else a[key] != b[key]))
    assert set(why) == {"부서가 아닌 말만 적힌 지정 검수자: 빈 검수 화면 대신 403", "듣지 않던 값이 화면에서 사라짐", "주 부서가 비어 자기 부서까지인 규칙이 안 닿음"}, why
