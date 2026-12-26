"""관리 화면의 권한 규칙(`feature_permissions`)의 시험 자료."""
from rag_shared.policy_settings.feature_permissions import DEFAULT_FEATURE_PERMISSIONS, FeaturePermissions


def feature_rules(*rows) -> FeaturePermissions:
    """(누가, 어디까지, 하는 일)의 줄. 누가는 역할 이름 하나거나 `who` 전체."""
    return FeaturePermissions.model_validate({"rules": [{"who": who if isinstance(who, dict) else {"roles": [who]}, "scope": scope, "actions": list(actions)} for who, scope, actions in rows]})


def without(*features: str) -> FeaturePermissions:
    """기본값에서 이 일들을 뺀 것."""
    return feature_rules(*((rule.who.model_dump(), rule.scope, left) for rule in DEFAULT_FEATURE_PERMISSIONS.rules if (left := [name for name in rule.actions if name not in features])))
