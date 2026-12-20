"""역할 → 기능 의존성(정책 설정화 계획 1.2): 요청에 고정한 스냅샷의 `admin_features` 를 읽는다. 기본값은 지금 동작과 같다."""
import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import UUID

import pytest

from rag_api.adapters.rest.deps import feedback_review_scope, require_feature, require_review_manager
from rag_api.contracts.feedback_review import ReviewListQuery
from rag_api.feedback import detail, export
from rag_api.feedback.review import _page_query, review_scope
from rag_shared.errors import ApiError
from rag_shared.policy_settings import DEFAULTS, parse_setting
from rag_shared.auth_context import AuthContext


def request(admin_features=None):
    snap = SimpleNamespace(active_pack="base", admin_features=admin_features or DEFAULTS["admin_features"])
    return SimpleNamespace(state=SimpleNamespace(), app=SimpleNamespace(state=SimpleNamespace(settings_snapshot=snap)))


def ctx(role, dept="FIN"):
    return AuthContext(principal_type="user", status="ACTIVE", role=role, dept_code=dept, active_pack="base",
                       snapshot_at=datetime(2026, 12, 21, tzinfo=UTC))


def status(coro):
    try:
        asyncio.run(coro)
    except ApiError as e:
        return e.http_status
    return 200


def test_review_manager_default_matches_the_old_role_tuple():
    req = request()
    assert [status(require_review_manager(req, ctx(r))) for r in ("ADMIN", "DEPT_MANAGER", "EMPLOYEE", "NEW_HIRE")] == [200, 200, 403, 403]
    assert status(require_review_manager(req, ctx("DEPT_MANAGER", None))) == 503  # own_dept 인데 주 부서 없음
    assert status(require_review_manager(req, ctx("ADMIN", None))) == 200
    assert [feedback_review_scope(req, r) for r in ("ADMIN", "DEPT_MANAGER", "EMPLOYEE")] == ["all", "own_dept", None]


def test_review_manager_follows_the_setting_not_role_names():
    req = request(parse_setting("admin_features", {"feedback_review": {"roles": {"ADMIN": {"scope": "all"},
                                                                                  "EMPLOYEE": {"scope": "own_dept"}}}}))
    assert [status(require_review_manager(req, ctx(r))) for r in ("ADMIN", "DEPT_MANAGER", "EMPLOYEE")] == [200, 403, 200]
    assert status(require_review_manager(req, ctx("EMPLOYEE", " "))) == 503
    assert feedback_review_scope(req, "EMPLOYEE") == "own_dept"


def test_review_list_narrows_by_the_setting_scope_not_role_names():
    req = request(parse_setting("admin_features", {"feedback_review": {"roles": {"ADMIN": {"scope": "own_dept"},
                                                                                  "EMPLOYEE": {"scope": "own_dept"}}}}))
    now = datetime(2026, 12, 21, 3, tzinfo=UTC)

    def narrowed(role, scope):
        sql, args = _page_query(ReviewListQuery(), asyncio.run(review_scope(Conn(), ctx(role), now, scope)))
        return "d.dept_owner = $" in sql and "FIN" in args

    assert [narrowed(r, feedback_review_scope(req, r)) for r in ("EMPLOYEE", "ADMIN")] == [True, True]
    assert narrowed("ADMIN", feedback_review_scope(request(), "ADMIN")) is False  # 기본값 ADMIN all
    assert narrowed("DEPT_MANAGER", feedback_review_scope(request(), "DEPT_MANAGER")) is True


class Conn:
    """보관 범위(`audit.partition_range`)는 2026 Q4 ~, 신고 상세 조회는 행 없음(404)."""
    kept = (datetime(2026, 10, 1, tzinfo=UTC), datetime(2027, 1, 1, tzinfo=UTC))

    async def fetchrow(self, sql, *args):
        if "pg_inherits" in sql:
            return {"lower": self.kept[0], "upper": self.kept[1]} if self.kept else {"lower": None, "upper": None}
        self.sql, self.args = sql, args


def test_review_scope_lower_bound_is_the_attached_partitions():
    """하한은 붙은 정규 파티션의 가장 이른 하한(앱이 분기 수를 갖지 않음), 위쪽 끝은 UTC 지금 분기의 끝, 파티션이 없으면 빈 범위."""
    now = datetime(2026, 12, 21, 3, tzinfo=UTC)
    where = asyncio.run(review_scope(Conn(), ctx("ADMIN"), now, "all"))
    assert where.args == (Conn.kept[0], datetime(2027, 1, 1, tzinfo=UTC))
    five = Conn()
    five.kept = (datetime(2025, 10, 1, tzinfo=UTC), datetime(2027, 4, 1, tzinfo=UTC))  # 이관 전 5번째 분기까지 붙음
    assert asyncio.run(review_scope(five, ctx("ADMIN"), now, "all")).args == (five.kept[0], datetime(2027, 1, 1, tzinfo=UTC))
    empty = Conn()
    empty.kept = None
    assert asyncio.run(review_scope(empty, ctx("ADMIN"), now, "all")).text == "FALSE"


def test_detail_and_export_narrow_by_the_setting_scope_not_role_names():
    """상세 · 처리(`detail.load`)와 내보내기(`export._window`)도 목록과 같은 `review_scope(conn, ctx, at, scope)`."""
    req = request(parse_setting("admin_features", {"feedback_review": {"roles": {"ADMIN": {"scope": "own_dept"}}}}))
    now = datetime(2026, 12, 21, 3, tzinfo=UTC)

    def detail_narrowed(role, scope):
        conn = Conn()
        with pytest.raises(ApiError):  # 행 없음 → 404
            asyncio.run(detail.load(conn, UUID(int=1), detail.Caller(ctx(role), {}, "t", None, scope, DEFAULTS["feedback_policy"], ())))
        return "d.dept_owner = $" in conn.sql and "FIN" in conn.args

    assert detail_narrowed("ADMIN", feedback_review_scope(req, "ADMIN")) is True
    assert detail_narrowed("ADMIN", feedback_review_scope(request(), "ADMIN")) is False
    assert detail_narrowed("DEPT_MANAGER", feedback_review_scope(request(), "DEPT_MANAGER")) is True
    where = export._window(asyncio.run(review_scope(Conn(), ctx("ADMIN"), now, feedback_review_scope(req, "ADMIN"))), None, None)
    assert "d.dept_owner = $" in where.text and "FIN" in where.args


@pytest.mark.parametrize("feature", ["audit_logs", "ontology", "golden_export"])
def test_role_list_feature_default_is_admin_only_and_empty_list_turns_it_off(feature):
    assert [status(require_feature(feature)(request(), ctx(r))) for r in ("ADMIN", "DEPT_MANAGER", "EMPLOYEE")] == [200, 403, 403]
    off = request(parse_setting("admin_features", {feature: {"roles": []}}))
    assert status(require_feature(feature)(off, ctx("ADMIN"))) == 403


def test_golden_export_can_open_to_another_role_and_unknown_feature_is_refused():
    req = request(parse_setting("admin_features", {"golden_export": {"roles": ["ADMIN", "EMPLOYEE"]}}))
    assert status(require_feature("golden_export")(req, ctx("EMPLOYEE"))) == 200
    with pytest.raises(ValueError):
        require_feature("feedback_review")
