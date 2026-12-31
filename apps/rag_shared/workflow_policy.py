"""올리기 · 검수의 답(접수 앱 · APP · 사규 빌더 공용). 규칙은 설정 `upload_review_permissions`, 판정은 `policy.permission`.

이 파일의 이름은 이미지의 DB 계약 검사(`rag_shared.image_db`)가 봅니다.
"""
from collections.abc import Iterable, Mapping
from typing import Any, Literal, NamedTuple
from uuid import UUID

from rag_shared.auth_context import AuthContext, pin_settings_snapshot
from rag_shared.errors import NOT_ALLOWED
from rag_shared.policy.document_view import Reader
from rag_shared.policy.permission import PUBLISHES, UPLOADS, Action, Decision, Granted, Rule, covers, decide, granted, only_dept_missing
from rag_shared.policy.who import ANY, own_dept
from rag_shared.policy_settings.upload_review_permissions import DEFAULT_UPLOAD_REVIEW_PERMISSIONS, UploadReviewPermissions

REVIEWS = (Action.APPROVE, Action.REJECT)
_UPLOAD_ACTIONS = (*UPLOADS.values(), Action.CHANGE_DOC_TYPE, *PUBLISHES.values())
REVIEW_REASONS = ("low_confidence", "sensitive_dept", "manual_review")
_OWN_UPLOAD = {Action.APPROVE: "본인이 올린 문서는 직접 승인할 수 없습니다.", Action.REJECT: "본인이 올린 문서는 직접 반려할 수 없습니다."}


class UploadAnswer(NamedTuple):
    refused: Literal["role_required", "dept_forbidden", "grade_a_denied"] | None  # 감사의 까닭
    requires_review: bool = False
    waiting: bool = False  # 검수로 갈 판인데 검수를 기다리는 판이 이미 있음
    hidden: bool = False  # 볼 수 없는 문서라 없는 문서와 같은 404 로 답할 것


class PendingVersion(NamedTuple):
    """검수를 기다리는 판이 게시되면 문서가 될 종류 · 등급과, 그 판을 올린 사람."""
    doc_type: str
    security_level: str
    uploaded_by: UUID | None


def upload_review_policy(request) -> UploadReviewPermissions:
    """요청에 고정한 설정 스냅샷의 값(APP · PIPE 공용, 계획 0.2: 한 요청 안에서는 한 판).
    `app.state.upload_review_policy` 는 시험 통로(`create_app(upload_review_policy=)`)라 있으면 스냅샷의 값을 덮음."""
    override = getattr(request.app.state, "upload_review_policy", None)
    if override is not None:
        return override
    snap = pin_settings_snapshot(request)
    # 스냅샷 없는 앱은 lifespan 을 건너뛴 시험뿐(APP · PIPE 는 스냅샷을 못 읽으면 뜨지 않음) — 부서 맵의 app.state 대체와 같은 꼴
    return snap.upload_review_permissions if snap is not None else DEFAULT_UPLOAD_REVIEW_PERMISSIONS


def evaluate_upload(policy: UploadReviewPermissions, g: Granted, new: Mapping[str, Any], now: Mapping[str, Any] | None = None) -> UploadAnswer:
    """올려도 되는지와, 검수 없이 게시되는지. `g` 는 이 사람에게 맞는 `policy.rules`.

    `new` 는 올린 것의 소관 · 종류 · 등급 · 허용 부서, `now` 는 새 판이면 지금 문서의 같은 칸과 `has_pending_review`, 새 문서면 없음.
    새 판의 소관은 지금 문서로만 봄: 소관이나 열람 값을 바꾸는 새 판은 누구의 것이든 부르는 쪽이 거부함.
    올린 파일의 형식은 보지 않음: 검수는 올린 사람을 보고 켜고 끔."""
    mode, doc = ("new", new) if now is None else ("new_version", now)
    then = {"doc_type": new["doc_type"], "security_level": new["security_level"]}
    asked = [UPLOADS[mode], *([Action.CHANGE_DOC_TYPE] if then["doc_type"] != doc["doc_type"] else [])]
    answers = {action: decide(g, action, doc, then) for action in asked}
    for answer in answers.values():
        if answer.hidden:
            return UploadAnswer(answer.reason, hidden=True)
    refused = [action for action, answer in answers.items() if not answer.allowed]
    if refused:
        return UploadAnswer("dept_forbidden" if all(only_dept_missing(g, action, doc, then) for action in refused) else "role_required")
    if decide(g, PUBLISHES[mode], doc, then).allowed and not policy.denied_on_own(g.ctx, PUBLISHES[mode]):
        return UploadAnswer(None)
    return UploadAnswer(None, requires_review=True, waiting=policy.block_overwrite_pending_review and doc.get("has_pending_review", False))


def published_after(doc: Mapping[str, Any], pending: PendingVersion) -> Mapping[str, Any]:
    """승인 뒤 실제 게시되는 문서 값(`publish.py:104-110`): 종류는 새 판, 등급 · 열람 부서는 지금 문서."""
    return {"doc_type": pending.doc_type, "security_level": doc["security_level"], "allowed_depts": list(doc["allowed_depts"])}


def _pending_covered(g: Granted, action: Action, doc: Mapping[str, Any], pending: PendingVersion) -> bool:
    pending_doc = {**doc, "doc_type": pending.doc_type, "security_level": pending.security_level}
    return any(action in rule.actions and covers(rule, g.ctx, pending_doc) for rule in g.rules)


def review_decision(g: Granted, action: Literal[Action.APPROVE, Action.REJECT], doc: Mapping[str, Any],
                    pending: PendingVersion | None = None) -> Decision:
    """검수 승인 · 반려 판정: 승인의 자기 열림은 게시 뒤 실제 값(`published_after`)으로, 판 등급은 검수 규칙(`covers`)으로 나눠 계산."""
    if pending is None:
        return decide(g, action, doc, doc)
    if action is not Action.APPROVE:
        return decide(g, action, doc, {"doc_type": pending.doc_type, "security_level": pending.security_level})
    res = decide(g, action, doc, published_after(doc, pending))
    if res.allowed and pending.security_level != doc["security_level"]:
        return res if _pending_covered(g, action, doc, pending) else Decision(False, "role_required")
    return res


def own_upload_refusal(policy: UploadReviewPermissions, g: Granted, action: Literal[Action.APPROVE, Action.REJECT],
                       pending: PendingVersion | None) -> str | None:
    """자기가 올린 판의 승인 · 반려 금지 문구. 해당 없으면 None."""
    if pending is None or pending.uploaded_by != g.ctx.user_id:
        return None
    return _OWN_UPLOAD[action] if policy.denied_on_own(g.ctx, action) else None


def can_open_review(g: Granted, doc: Mapping[str, Any], pending: PendingVersion) -> bool:
    """변경점을 볼 수 있는지: 승인이나 반려 가운데 하나라도 할 수 있음. 자기가 올린 것인지는 안 봄."""
    return any(review_decision(g, action, doc, pending).allowed for action in REVIEWS)


def evaluate_review(policy: UploadReviewPermissions, g: Granted, action: Literal[Action.APPROVE, Action.REJECT], doc: Mapping[str, Any],
                    pending: PendingVersion | None = None) -> str | None:
    """승인 · 반려를 막는 글, 되면 None. `pending` 이 없으면 문서에 그 행위가 되는지만 봄."""
    if not review_decision(g, action, doc, pending).allowed:
        return NOT_ALLOWED
    return own_upload_refusal(policy, g, action, pending)


def _merged(lists: Iterable[Iterable[str]]) -> list[str]:
    return list(dict.fromkeys(value for values in lists for value in values))


def _dept_owners(rule: Rule, ctx: AuthContext) -> list[str]:
    """이 사람에게 이 규칙이 닿는 소관 부서. 모든 부서는 `*`. 비면 어느 문서에도 안 닿음(자기 부서까지인데 주 부서가 빔)."""
    if rule.scope == "all":
        return list(ANY)
    if rule.scope == "own_dept":
        return [own_dept(ctx)] if own_dept(ctx) is not None else []
    return list(rule.scope)


def capabilities_for(policy: UploadReviewPermissions, who: Reader) -> dict[str, Any]:
    """화면에 알려 줄 값. `upload_rules` 로 내는 답은 접수의 답과 같고, 나머지 올리기 칸은 규칙들을 합친 것이라 규칙이 여럿이면 넉넉함.

    `upload_rules` 읽는 법: 올리기와, 종류가 바뀌면 `change_doc_type` 을 문서의 지금 값과 새 값에 각각 견줌(새 문서는 새 값만).
    저마다 어느 줄에든 맞으면 됨. 검수 없이 게시되는지는 `publish_*` 로 같은 법으로."""
    ctx = who.ctx
    uploads = [rule for rule in granted(who, policy.rules).rules if set(UPLOADS.values()) & set(rule.actions) and _dept_owners(rule, ctx)]
    shown = [action for action in _UPLOAD_ACTIONS if not policy.denied_on_own(ctx, action)]
    direct = [rule for rule in uploads if set(PUBLISHES.values()) & set(rule.actions) & set(shown)]
    reviews = granted(who, policy.review_rules).rules  # 검수 화면의 입구와 같은 판정
    return {
        "can_upload": bool(uploads),
        "allowed_doc_types": _merged(rule.doc_types for rule in uploads),
        "allowed_security_levels": _merged(rule.security_levels for rule in uploads),
        "allowed_modes": [mode for mode, action in UPLOADS.items() if any(action in rule.actions for rule in uploads)],
        "own_dept_only": all(rule.scope == "own_dept" for rule in uploads),
        "always_requires_review": not direct,
        "auto_publish_doc_types": _merged(rule.doc_types for rule in direct),
        "can_review": bool(reviews),
        "is_designated_reviewer": any(rule.who.users != ANY for rule in reviews),
        "can_self_approve": bool(reviews) and not policy.denied_on_own(ctx, Action.APPROVE),
        "upload_rules": [{"actions": [action for action in rule.actions if action in shown], "dept_owners": _dept_owners(rule, ctx),
                          "doc_types": list(rule.doc_types), "security_levels": list(rule.security_levels)} for rule in uploads],
    }
