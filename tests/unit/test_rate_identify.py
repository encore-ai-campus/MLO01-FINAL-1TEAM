"""호출 한도 주체(identify)의 익명 주소 갈래 — 범위(scope) 붙은 IPv6 거절과 IPv4 대응 주소 접기."""
from datetime import datetime
from uuid import UUID

import pytest

from rag_shared.auth_context import AuthContext
from rag_shared.current_version import KST
from rag_shared.rate_limits import PolicyUnavailable, Subject, identify, user_profile


def context(kind, **kw):
    return AuthContext(principal_type=kind, active_pack="base", snapshot_at=datetime(2026, 12, 20, tzinfo=KST), **kw)


@pytest.mark.parametrize("host, want", [
    ("192.0.2.4", "192.0.2.4"),
    ("::ffff:192.0.2.4", "192.0.2.4"),
    ("2001:0db8::0001", "2001:db8::1"),
])
def test_anonymous_address_is_normalized(host, want):
    assert identify(context("anonymous"), host) == Subject("ip", "anonymous", want)


@pytest.mark.parametrize("host", ["fe80::1%en0", "::ffff:192.0.2.4%1", "proxy.local", "", None])
def test_scoped_or_unparsable_address_is_unavailable(host):
    with pytest.raises(PolicyUnavailable, match="invalid authentication context or unavailable client address"):
        identify(context("anonymous"), host)


@pytest.mark.parametrize("role, profile", [("COMPANY_ADMIN", "manager"), ("ADMIN", "manager"), ("DEPT_MANAGER", "manager"), ("EMPLOYEE", "employee"), ("NEW_HIRE", "employee"), ("DIVISION_HEAD", "employee")])
def test_every_role_has_a_profile(role, profile):
    """회사가 만든 역할도. 없으면 관리 · 신고 · 추천 질문이 모두 503 이 됨."""
    ctx = context("user", user_id=UUID(int=1), status="ACTIVE", role=role)
    assert user_profile(ctx) == profile and identify(ctx, None) == Subject("user", profile, str(UUID(int=1)))


def test_user_without_profile_falls_through_to_unavailable():
    with pytest.raises(PolicyUnavailable):
        identify(context("user", user_id=UUID(int=1), status="ACTIVE"), "192.0.2.4")
