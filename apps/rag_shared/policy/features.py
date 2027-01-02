"""관리 화면의 일(감사 · 사전 · 신고 · 내보내기 · 업무 팩 · 추천 질문 · 정책 설정 · 남의 업로드 작업 · 규정 충돌과 지식의 할 일 · 부서)을 누가 어느 부서까지 하는지. 그 화면에 들어가는 문만 정함: 안에서 볼 수 없는 문서의 것은 화면마다 `Reader` 로 가림.

문서를 고르지 않는 규칙이라 `permission.Rule` 의 종류 · 등급 칸이 없다. 회사가 적는 규칙은 `policy_settings.feature_permissions`, 역할 이름은 여기서 모른다.
"""
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Annotated, Literal, get_args

from pydantic import AfterValidator, model_validator

from rag_shared.policy.document_view import Reader
from rag_shared.policy.permission import Granted, granted
from rag_shared.policy.who import ANY, COMPANY_ADMIN, PolicyModel, Scope, Who, listed, own_dept

Feature = Literal["view_audit", "edit_dictionary", "review_feedback", "export_golden", "manage_packs", "edit_dept_questions", "edit_public_questions",
                  "edit_settings", "view_uploads", "review_knowledge", "manage_departments"]
FEATURES: tuple[Feature, ...] = get_args(Feature)
BY_DEPT = frozenset({"review_feedback", "edit_dept_questions", "view_uploads", "review_knowledge"})  # 부서로 나눌 수 있는 일. 나머지는 부서가 없음


class FeatureRule(PolicyModel):
    who: Who
    scope: Scope  # 신고는 인용한 문서의 소관 부서, 추천 질문은 그 부서, 업로드 작업은 올린 문서의 소관 부서, 지식의 할 일은 문서의 지금 소관 부서
    actions: Annotated[tuple[Feature, ...], AfterValidator(listed)]

    @model_validator(mode="after")
    def check_scope(self):
        if self.scope != "all" and (whole := [action for action in self.actions if action not in BY_DEPT]):
            raise ValueError(f"{whole[0]} has no department: use the scope 'all'")
        return self


# 전사 관리자의 규칙. 검증을 지나지 않는 까닭은 `permission.EVERYTHING` 과 같음
EVERY_FEATURE = FeatureRule.model_construct(who=Who.model_construct(roles=(COMPANY_ADMIN,), depts=ANY, users=ANY), scope="all", actions=FEATURES)


@dataclass(frozen=True)
class Features:
    """한 사람에게 맞는 줄만 추린 것."""
    granted: Granted

    def granted_for(self, feature: Feature) -> Granted:
        return Granted(self.granted.who, tuple(rule for rule in self.granted.rules if feature in rule.actions))

    def may(self, feature: Feature) -> bool:
        return bool(self.granted_for(feature).rules)

    def needs_dept(self, feature: Feature) -> bool:
        """맞는 줄이 모두 자기 부서까지인데 주 부서를 모름."""
        return self.granted_for(feature).needs_dept

    def depts(self, feature: Feature) -> Literal["all"] | tuple[str, ...]:
        """이 일을 할 수 있는 부서: 맞는 줄을 모두 합친 것. 비면 아무 부서도 아님."""
        rules, mine = self.granted_for(feature).rules, own_dept(self.granted.ctx)
        if any(rule.scope == "all" for rule in rules):
            return "all"
        named = (((mine,) if mine else ()) if rule.scope == "own_dept" else rule.scope for rule in rules)
        return tuple(dict.fromkeys(code for codes in named for code in codes))


def features(who: Reader, rules: Iterable[FeatureRule]) -> Features:
    return Features(granted(who, rules, EVERY_FEATURE))
