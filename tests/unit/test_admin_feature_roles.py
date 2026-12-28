"""역할 → 기능 의존성(정책 설정화 계획 1.2): 요청에 고정한 스냅샷의 `admin_features` 를 읽는다. 기본값은 지금 동작과 같다."""
import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import UUID

import pytest

from readers import default_reader
from rag_api.adapters.rest.deps import feedback_review_scope, require_doc_admin, require_doc_manager, require_feature, require_review_manager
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


def test_the_company_administrator_is_in_every_feature_without_being_written():
    off = parse_setting("admin_features", {"audit_logs": {"roles": []}, "ontology": {"roles": []}, "golden_export": {"roles": []}, "feedback_review": {"roles": {}}})
    company_admin = ctx("COMPANY_ADMIN", None)
    assert feedback_review_scope(request(off), company_admin) == "all" and status(require_review_manager(request(off), company_admin)) == 200
    assert [status(require_feature(name)(request(off), company_admin)) for name in ("audit_logs", "ontology", "golden_export")] == [200] * 3
    assert [status(ask(company_admin)) for ask in (require_doc_manager, require_doc_admin)] == [200] * 2
    assert [status(ask(ctx("DIVISION_HEAD"))) for ask in (require_doc_manager, require_doc_admin)] == [403] * 2


def test_review_manager_default_matches_the_old_role_tuple():
    req = request()
    assert [status(require_review_manager(req, ctx(r))) for r in ("ADMIN", "DEPT_MANAGER", "EMPLOYEE", "NEW_HIRE")] == [200, 200, 403, 403]
    assert status(require_review_manager(req, ctx("DEPT_MANAGER", None))) == 503  # own_dept 인데 주 부서 없음
    assert status(require_review_manager(req, ctx("ADMIN", None))) == 200
    assert [feedback_review_scope(req, ctx(r)) for r in ("ADMIN", "DEPT_MANAGER", "EMPLOYEE")] == ["all", "own_dept", None]


def test_review_manager_follows_the_setting_not_role_names():
    req = request(parse_setting("admin_features", {"feedback_review": {"roles": {"ADMIN": {"scope": "all"},
                                                                                  "EMPLOYEE": {"scope": "own_dept"}}}}))
    assert [status(require_review_manager(req, ctx(r))) for r in ("ADMIN", "DEPT_MANAGER", "EMPLOYEE")] == [200, 403, 200]
    assert status(require_review_manager(req, ctx("EMPLOYEE", " "))) == 503
    assert feedback_review_scope(req, ctx("EMPLOYEE")) == "own_dept"


def test_review_list_narrows_by_the_setting_scope_not_role_names():
    req = request(parse_setting("admin_features", {"feedback_review": {"roles": {"ADMIN": {"scope": "own_dept"},
                                                                                  "EMPLOYEE": {"scope": "own_dept"}}}}))
    def narrowed(role, scope):
        sql, args = _page_query(ReviewListQuery(), asyncio.run(review_scope(Conn(), ctx(role), scope)))
        return "d.dept_owner = $" in sql and "FIN" in args

    assert [narrowed(r, feedback_review_scope(req, ctx(r))) for r in ("EMPLOYEE", "ADMIN")] == [True, True]
    assert narrowed("ADMIN", feedback_review_scope(request(), ctx("ADMIN"))) is False  # 기본값 ADMIN all
    assert narrowed("DEPT_MANAGER", feedback_review_scope(request(), ctx("DEPT_MANAGER"))) is True


class Conn:
    """붙은 정규 파티션(`audit.partition_ranges`)은 2026 Q4 하나, 신고 상세 조회는 행 없음(404)."""
    kept = [(datetime(2026, 10, 1, tzinfo=UTC), datetime(2027, 1, 1, tzinfo=UTC))]

    async def fetch(self, sql, *args):
        assert "pg_inherits" in sql and args == ("public.answer_feedback",)
        return [{"lo": lo, "hi": hi} for lo, hi in self.kept]

    async def fetchrow(self, sql, *args):
        self.sql, self.args = sql, args


def test_review_scope_is_each_attached_regular_partition():
    """붙은 정규 파티션마다 `[하한, 상한)` 을 OR 로(가운데 빈 분기 · 마지막 상한 뒤는 빠짐, 앱이 분기 수를 갖지 않음), 없으면 빈 범위."""
    where = asyncio.run(review_scope(Conn(), ctx("ADMIN"), "all"))
    assert (where.text, where.args) == ("(FALSE OR (f.created_at >= $? AND f.created_at < $?))", tuple(Conn.kept[0]))
    gap = Conn()
    gap.kept = [(datetime(2025, 10, 1, tzinfo=UTC), datetime(2026, 1, 1, tzinfo=UTC)), Conn.kept[0]]  # 가운데 2026 Q1 ~ Q3 없음
    where = asyncio.run(review_scope(gap, ctx("ADMIN"), "all"))
    assert where.text.count(" OR (f.created_at >= $? AND f.created_at < $?)") == 2
    assert where.args == (*gap.kept[0], *gap.kept[1])
    empty = Conn()
    empty.kept = []
    assert asyncio.run(review_scope(empty, ctx("ADMIN"), "all")).text == "(FALSE)"


def test_detail_and_export_narrow_by_the_setting_scope_not_role_names():
    """상세 · 처리(`detail.load`)와 내보내기(`export._window`)도 목록과 같은 `review_scope(conn, ctx, scope)`."""
    req = request(parse_setting("admin_features", {"feedback_review": {"roles": {"ADMIN": {"scope": "own_dept"}}}}))

    def detail_narrowed(role, scope):
        conn = Conn()
        with pytest.raises(ApiError):  # 행 없음 → 404
            asyncio.run(detail.load(conn, UUID(int=1), detail.Caller(default_reader(ctx(role)), {}, "t", None, scope, DEFAULTS["feedback_policy"], (), (), split=lambda version: {})))
        return "d.dept_owner = $" in conn.sql and "FIN" in conn.args

    assert detail_narrowed("ADMIN", feedback_review_scope(req, ctx("ADMIN"))) is True
    assert detail_narrowed("ADMIN", feedback_review_scope(request(), ctx("ADMIN"))) is False
    assert detail_narrowed("DEPT_MANAGER", feedback_review_scope(request(), ctx("DEPT_MANAGER"))) is True
    where = export._window(asyncio.run(review_scope(Conn(), ctx("ADMIN"), feedback_review_scope(req, ctx("ADMIN")))), None, None)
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
