"""정책 저장이 거절될 때 알려 주는 칸(`error.field`): 화면이 찾을 수 있게 보낸 값의 자리만 남고, 검사기가 끼워 넣는 갈래 이름은 없음."""
import pytest

from rag_api.settings.policies import _validated
from rag_shared.errors import ApiError
from rag_shared.policy_settings import DEFAULTS

ROW = {"who": {"roles": ["DEPT_MANAGER"]}, "scope": "own_dept", "actions": ["review_feedback"]}


@pytest.mark.parametrize("row, field", [
    ({"scope": ["*"]}, "rules.0.scope"), ({"scope": "FIN"}, "rules.0.scope"), ({"scope": {}}, "rules.0.scope"), ({"scope": 1}, "rules.0.scope"), ({"scope": ["FIN", "D" * 33]}, "rules.0.scope"),
    ({"typo": 1}, "rules.0.typo"), ({"who": {}}, "rules.0.who"), ({"who": {"roles": ["COMPANY_ADMIN"]}}, "rules.0.who.roles"), ({"actions": ["browse"]}, "rules.0.actions.0")])
def test_the_field_is_a_place_in_the_value_that_was_sent(row, field):
    with pytest.raises(ApiError) as refused:
        _validated("feature_permissions", {"rules": [ROW | row]})
    assert refused.value.extra["field"].startswith(f"value.{field}") and "[" not in refused.value.extra["field"], refused.value.extra
    assert refused.value.message.startswith(refused.value.extra["field"])


@pytest.mark.parametrize("key", ["document_permissions", "document_view_permissions", "upload_review_permissions"])
def test_the_other_permission_settings_name_the_same_place(key):
    raw = DEFAULTS[key].model_dump(mode="json")
    raw["rules"][0]["scope"] = ["*"]
    with pytest.raises(ApiError) as refused:
        _validated(key, raw)
    assert refused.value.extra["field"] == "value.rules.0.scope"


def test_a_missing_item_is_still_named():
    with pytest.raises(ApiError) as refused:
        _validated("feature_permissions", {"rules": [{k: v for k, v in ROW.items() if k != "actions"}]})
    assert refused.value.extra["field"] == "value.rules.0.actions"
