"""관리 화면의 권한 규칙: 누가 · 무슨 일을 · 어느 부서까지. 옛 설정 `admin_features` 를 대신한다. DB CHECK(증분 20261231_05)와 판정이 같고 통합 시험이 견준다.

- 0줄이면 전사 관리자만 한다. 여러 줄이 맞으면 합친다.
- 열어도 볼 수 없는 문서의 것은 그 화면이 가린다(감사 상세 · 용어 · 후보 · 신고의 인용과 답변).
"""
from rag_shared.policy.features import FEATURES, FeatureRule
from rag_shared.policy.who import PolicyModel
from rag_shared.policy_settings.admin_features import AdminFeatures


class FeaturePermissions(PolicyModel):
    rules: tuple[FeatureRule, ...]


# 회사가 안 바꿨을 때. 감사 19차 83줄 · 22차 36줄, 사전 14차 38 · 81줄, 신고 22차 56줄, 내보내기 22차 39줄, 업무 팩 25차 36줄 · 22차 44줄,
# 부서 질문 26차 82줄(시스템 관리자가 모든 부서를 고치는 것은 원문 없음), 공개 질문 22차 43 · 91줄,
# 정책 설정과 남의 업로드 작업은 시스템 관리자로 정해 두던 일(정책 설정 명세 3.2, 업로드 명세 4.1). 업로드 작업은 처리 여부와 장애만이고 문서는 볼 수 있을 때만.
# 지식의 할 일과 부서 관리는 기본 규칙대로(부서 관리자는 자기 부서의 지식의 할 일까지)
DEFAULT_FEATURE_PERMISSIONS = FeaturePermissions.model_validate({"rules": [
    {"who": {"roles": ["ADMIN"]}, "scope": "all", "actions": FEATURES},
    {"who": {"roles": ["DEPT_MANAGER"]}, "scope": "own_dept", "actions": ["review_feedback", "edit_dept_questions", "review_knowledge"]},
]})
_NOT_IN_THE_OLD = ("manage_packs", "edit_dept_questions", "edit_public_questions", "edit_settings", "view_uploads", "review_knowledge", "manage_departments")  # 옛 설정에 칸이 없어 기본 규칙대로이던 일


def from_admin_features(old: AdminFeatures) -> FeaturePermissions:
    """옛 설정을 뜻이 같은 규칙으로. 옛 설정에 없던 일은 옛 값과 상관없이 기본 줄로 더함. 역할과 범위가 같은 줄은 하나로 모음."""
    rows = [(rule.who.roles, rule.scope, action) for rule in DEFAULT_FEATURE_PERMISSIONS.rules for action in rule.actions if action in _NOT_IN_THE_OLD]
    for action, setting in (("view_audit", old.audit_logs), ("edit_dictionary", old.ontology), ("export_golden", old.golden_export)):
        rows += [(setting.roles, "all", action)] if setting.roles else []  # 비운 목록은 끈 것
    rows += [((role,), rule.scope, "review_feedback") for role, rule in old.feedback_review.roles.items()]
    merged: dict[tuple, list[str]] = {}
    for roles, scope, action in rows:
        merged.setdefault((roles, scope), []).append(action)
    return FeaturePermissions.model_validate({"rules": [
        {"who": {"roles": roles}, "scope": scope, "actions": sorted(actions, key=FEATURES.index)} for (roles, scope), actions in merged.items()]})
