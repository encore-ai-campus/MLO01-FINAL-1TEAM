"""문서 관리의 권한 규칙: 누가 · 무엇을 · 어느 소관 부서까지 · 어떤 종류와 등급의 문서에.

한 가지라도 할 수 있는 문서는 목록과 상세에 보이므로 `browse` 가 빠지면 채운다. 올리기 · 검수 규칙은 `upload_review_permissions` 에 있다.
"""
from typing import Annotated, Literal, get_args

from pydantic import AfterValidator

from rag_shared.policy.permission import Rule
from rag_shared.policy.who import PolicyModel, listed

ManageAction = Literal["browse", "view_rejections", "abandon", "unpublish", "extend", "expire", "verify", "set_discoverable",
                       "rollback", "reactivate", "update_acl", "change_owner"]


def _with_browse(actions: tuple[str, ...]) -> tuple[str, ...]:
    return actions if "browse" in actions else ("browse", *actions)


def _some_rules(rules: tuple) -> tuple:
    if not rules:
        raise ValueError("must not be empty")
    return rules


class DocumentRule(Rule):
    actions: Annotated[tuple[ManageAction, ...], AfterValidator(listed), AfterValidator(_with_browse)]


class DocumentPermissions(PolicyModel):
    rules: Annotated[tuple[DocumentRule, ...], AfterValidator(_some_rules)]


# 회사가 안 바꿨을 때: 시스템 관리자는 모두, 부서 관리자는 자기 부서 소관 문서의 상태만. 존재 공개도 열람 값이라 시스템 관리자의 일(16차 239줄, 22차 78줄)
DEFAULT_DOCUMENT_PERMISSIONS = DocumentPermissions.model_validate({"rules": [
    {"who": {"roles": ["ADMIN"]}, "scope": "all", "actions": get_args(ManageAction)},
    {"who": {"roles": ["DEPT_MANAGER"]}, "scope": "own_dept",
     "actions": ["browse", "view_rejections", "abandon", "unpublish", "extend", "expire", "verify"]},
]})
