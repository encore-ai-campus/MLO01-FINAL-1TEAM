"""정책 설정화 W0-2: 옮기거나 설정으로 바꾼 판정이 고치기 전(`d368243b`)과 같은 결과를 내는지 고정 파일로 대조.

고정 파일 `tests/fixtures/policy_rules_before.json` 은 고치기 전 코드로 뜬 입력 · 결과다(만든 스크립트는 저장소 밖 증거 폴더).
"""
import itertools
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import ValidationError

from rag_api.auth.context import AuthContext
from rag_api.documents.admin.common import _validate_grade_depts
from rag_api.shared.reasons import check_reason
from rag_shared.cleanse import protect_pii, reason_pii
from rag_shared.errors import ApiError
from rag_shared.policy import approval_scope_fits, denial_reason
from rag_shared.policy.protection_sql import not_outside_sql
from rag_shared.policy_settings import DEFAULTS
from rag_shared.policy_settings.admin_features import AdminFeatures
from rag_shared import source_check

BEFORE = json.loads((Path(__file__).parents[1] / "fixtures" / "policy_rules_before.json").read_text(encoding="utf-8"))


def test_denial_reason_matches_the_three_old_copies():
    assert [[lv, denial_reason(lv)] for lv, _ in BEFORE["denial_reason"]] == BEFORE["denial_reason"]


def test_approval_scope_fits_moved_without_change_and_old_name_still_exported():
    levels, depts = BEFORE["levels"], BEFORE["depts"]
    got = "".join(str(int(approval_scope_fits({"security_level": dl, "allowed_depts": dd}, {"security_level": hl, "allowed_depts": hd})))
                  for dl, dd, hl, hd in itertools.product(levels, depts, levels, depts))
    assert got == BEFORE["approval_scope_fits"]
    assert source_check.approval_scope_fits is approval_scope_fits  # 체인에서 온 옛 이름(계획 4.3)
    with pytest.raises(AttributeError):
        source_check.no_such_name  # noqa: B018


def test_not_outside_sql_renders_the_same_text_and_args():
    for dept, extra, text, args in BEFORE["non_outside_grade_a_sql"]:
        ctx = AuthContext(principal_type="user", status="ACTIVE", role="DEPT_MANAGER", dept_code=dept, extra_depts=extra,
                          active_pack="base", snapshot_at=datetime(2026, 12, 21, tzinfo=UTC))
        sql = not_outside_sql(ctx, "d")
        assert (sql.text, [list(a) for a in sql.args]) == (text, args)


def test_grade_dept_pair_check_now_from_source_check_is_unchanged():
    levels, depts = BEFORE["levels"], BEFORE["depts"]
    assert [list(_validate_grade_depts(lv, dd)) for lv, dd in itertools.product(levels, depts)] == BEFORE["validate_grade_depts"]
    assert source_check.DEPT_LEVELS == ("A", "B")  # acl.py 의 ("A", "B") 사본 자리
    assert source_check.COMMON_DEPT == "COMMON"


def test_pii_checks_with_default_block_types_are_unchanged():
    block = DEFAULTS["input_pii_policy"].block_types
    assert [[t, list(reason_pii(t, block))] for t, _ in BEFORE["reason_pii"]] == BEFORE["reason_pii"]
    assert [[t, list(protect_pii(t, block))] for t, _ in BEFORE["protect_pii"]] == BEFORE["protect_pii"]
    for text, expected in BEFORE["check_reason"]:
        try:
            got = {"ok": list(check_reason(text, block))}
        except ApiError as e:
            got = {"error": [e.http_status, e.code, e.message, e.extra]}
        assert got == expected, text


def test_admin_features_validation_is_unchanged():
    for value, expected in BEFORE["admin_features"]:
        try:
            got = AdminFeatures.model_validate(value).model_dump(mode="json")
        except ValidationError:
            got = "rejected"
        assert got == expected, value
