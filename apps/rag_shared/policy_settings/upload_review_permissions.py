"""올리기 · 바로 게시 · 검수의 권한 규칙: 누가 · 무엇을 · 어느 소관 부서까지 · 어떤 종류와 등급의 문서에.

- 자기가 올린 것의 승인 · 반려 금지(`deny`)는 허용을 이긴다.
- 세 칸을 모두 적어야 한다: 빠뜨린 금지가 조용히 풀리지 않게.
- 올린 파일의 형식(`formats`)은 적지 않으면 모든 형식이다. 바로 게시가 든 줄은 꼭 적고, 검수가 든 줄은 적지 못한다. 한 사람에게 둘을 다 주려면 줄을 나눈다.
- 이 키를 저장한 적이 없으면 회사가 앞서 저장해 둔 `document_workflow_policy` 를 뜻이 같은 규칙으로 바꿔 읽는다(`from_workflow_policy`).
"""
from functools import cached_property
from typing import Annotated, Literal, get_args

from pydantic import AfterValidator, StrictBool, model_serializer, model_validator

from rag_shared.auth_context import AuthContext
from rag_shared.policy.permission import PUBLISHES, UPLOADS, Rule
from rag_shared.policy.who import ANY, SCOPE_WORDS, PolicyModel, Who, listed, who_is
from rag_shared.policy_settings.document_workflow_policy import ALL_ROLES, DesignatedReviewerRule, DocumentWorkflowPolicy, RoleReviewRule
from rag_shared.upload_formats import FORMATS, MARKDOWN, FormatName

UploadReviewAction = Literal["upload_new", "upload_version", "change_doc_type", "publish_new", "publish_version", "approve", "reject"]
ReviewAction = Literal["approve", "reject"]
REVIEWS: tuple[ReviewAction, ...] = get_args(ReviewAction)
NEEDS = {"publish_new": "upload_new", "publish_version": "upload_version", "change_doc_type": "upload_version"}


def _with_upload(actions: tuple[str, ...]) -> tuple[str, ...]:
    """바로 게시와 종류 바꾸기는 같은 줄에 그 올리기가 있어야 함. 채워 넣으면 적지 않은 올리기 권한이 열려 거부함."""
    missing = [f"{action} needs {NEEDS[action]} in the same rule" for action in actions if action in NEEDS and NEEDS[action] not in actions]
    if missing:
        raise ValueError(", ".join(missing))
    return actions


class UploadReviewRule(Rule):
    actions: Annotated[tuple[UploadReviewAction, ...], AfterValidator(listed), AfterValidator(_with_upload)]
    formats: Annotated[tuple[FormatName, ...], AfterValidator(listed)] = tuple(FORMATS)

    @model_validator(mode="after")
    def _formats_where_they_count(self):
        """바로 게시에서 빠뜨리면 글로 바꾼 문서까지 검수 없이 열리고, 검수하는 사람은 형식으로 나누지 않아 적어도 듣지 않음."""
        written = "formats" in self.model_fields_set
        if not written and set(PUBLISHES.values()) & set(self.actions):
            raise ValueError("formats is required in a rule that publishes")
        if written and set(REVIEWS) & set(self.actions):
            raise ValueError("formats is not allowed in a rule that approves or rejects: write a separate rule")
        return self

    @model_serializer(mode="wrap")
    def _written_only(self, dump):
        """적지 않은 `formats` 는 저장할 값과 응답에도 적지 않음: 조회한 검수 규칙을 그대로 다시 저장할 수 있게."""
        written = dump(self)
        if "formats" not in self.model_fields_set:
            written.pop("formats", None)
        return written


class Deny(PolicyModel):
    who: Who
    actions: Annotated[tuple[ReviewAction, ...], AfterValidator(listed)]
    when: Literal["uploaded_by_me"]  # 값이 하나뿐이어도 적게 함: 조건 없는 금지로 읽히지 않게


class UploadReviewPermissions(PolicyModel):
    rules: tuple[UploadReviewRule, ...]  # 비면 아무도 올리지도 검수하지도 못함
    deny: tuple[Deny, ...]
    block_overwrite_pending_review: StrictBool  # 검수를 기다리는 판이 있으면 검수로 갈 올리기를 막음

    @cached_property
    def review_rules(self) -> tuple[UploadReviewRule, ...]:
        """승인이나 반려가 든 줄만. 올리기의 줄까지 넘기면 올리기만 받은 사람에게 검수 화면이 열림."""
        return tuple(rule for rule in self.rules if set(REVIEWS) & set(rule.actions))

    def denied_on_own(self, ctx: AuthContext, action: str) -> bool:
        """자기가 올린 것이면 이 사람에게 금지되는 행위인지."""
        return any(action in deny.actions and who_is(deny.who, ctx) for deny in self.deny)


_KINDS = ["official_policy", "ojt_guide", "standard_template", "benchmark_reference"]  # 화면이 고르는 차례
_LEVELS = ["A", "B", "C", "D"]
# 회사가 안 바꿨을 때: 시스템 관리자는 Markdown 만 검수 없이 게시(글로 바꾼 문서는 사람이 한 번 봄), 부서 관리자는 자기 부서, 직원 · 신입은 자기 부서의 사규 아닌 B · C급을 검수로
DEFAULT_UPLOAD_REVIEW_PERMISSIONS = UploadReviewPermissions.model_validate({
    "rules": [
        {"who": {"roles": ["ADMIN"]}, "scope": "all", "doc_types": _KINDS, "security_levels": _LEVELS,
         "actions": ["upload_new", "upload_version", "change_doc_type", "approve", "reject"]},
        {"who": {"roles": ["ADMIN"]}, "scope": "all", "doc_types": _KINDS, "security_levels": _LEVELS, "formats": [MARKDOWN],
         "actions": ["upload_new", "upload_version", "publish_new", "publish_version"]},
        {"who": {"roles": ["DEPT_MANAGER"]}, "scope": "own_dept", "doc_types": _KINDS, "security_levels": _LEVELS,
         "actions": ["upload_new", "upload_version", "approve", "reject"]},
        {"who": {"roles": ["EMPLOYEE", "NEW_HIRE"]}, "scope": "own_dept", "doc_types": _KINDS[1:], "security_levels": ["B", "C"],
         "actions": ["upload_new", "upload_version"]},
    ],
    "deny": [{"who": {"roles": ["DEPT_MANAGER", "EMPLOYEE", "NEW_HIRE"]}, "actions": ["approve"], "when": "uploaded_by_me"}],
    "block_overwrite_pending_review": True,
})


def _whole(*rows: dict) -> list[dict]:
    """한 칸이라도 빈 줄은 어느 문서에도 안 닿던 값이라 적지 않음."""
    return [row for row in rows if all(row.values())]


def _upload_rows(old: DocumentWorkflowPolicy, role: str) -> list[dict]:
    rule = old.upload.roles[role]
    if not rule.enabled:
        return []
    where = {"who": {"roles": [role]}, "scope": "own_dept" if old.upload.non_admin_own_dept_only and role != "ADMIN" else "all"}
    uploads = [UPLOADS[mode].value for mode in rule.allowed_modes]
    if role in old.upload.allow_doc_type_change_roles and "upload_version" in uploads:
        uploads.append("change_doc_type")
    direct = [names[mode].value for names in (UPLOADS, PUBLISHES) for mode in rule.auto_publish_modes]  # 옛 검증이 올리기의 부분집합을 보장
    return _whole({**where, "doc_types": rule.allowed_doc_types, "security_levels": rule.allowed_security_levels, "actions": uploads},
                  {**where, "doc_types": rule.auto_publish_doc_types, "security_levels": rule.auto_publish_security_levels,
                   "formats": [MARKDOWN], "actions": direct})


def _review_row(rule: RoleReviewRule | DesignatedReviewerRule, who: dict, scope: str | list[str]) -> list[dict]:
    actions = [name for name, on in (("approve", rule.can_approve), ("reject", rule.can_reject)) if on]
    return _whole({"who": who, "scope": scope, "doc_types": rule.doc_types, "security_levels": _LEVELS, "actions": actions})


def from_workflow_policy(old: DocumentWorkflowPolicy) -> UploadReviewPermissions:
    """옛 설정을 뜻이 같은 규칙으로. 바로 게시는 문서의 지금 종류도 보게 되어, 종류를 바꾸며 검수를 건너뛰던 것만 닫힘.
    그때의 바로 게시는 Markdown 만의 것이라 그대로 적음."""
    rules = [row for role in ALL_ROLES for row in _upload_rows(old, role)]
    rules += [row for role, rule in old.review.roles.items() for row in _review_row(rule, {"roles": [role]}, rule.scope)]
    for rule in old.review.designated_reviewers:
        depts = "all" if rule.dept_codes == ANY else [code for code in rule.dept_codes if code not in SCOPE_WORDS]  # 그런 이름의 부서는 받지 않음
        rules += _review_row(rule, {"roles": ALL_ROLES, "users": [str(rule.user_id)]}, depts)
    bans = (("approve", old.review.block_self_approval_roles), ("reject", old.review.block_self_reject_roles))
    return UploadReviewPermissions.model_validate({
        "rules": rules, "deny": [{"who": {"roles": roles}, "actions": [action], "when": "uploaded_by_me"} for action, roles in bans if roles],
        "block_overwrite_pending_review": old.upload.block_overwrite_pending_review})
