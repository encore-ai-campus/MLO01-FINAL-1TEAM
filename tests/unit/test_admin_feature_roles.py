"""관리 화면의 문: 요청에 고정한 스냅샷의 `feature_permissions` 를 읽고, 신고의 범위 SQL 이 그 부서들로 좁아지는지. 규칙의 판정은 `test_feature_permissions`."""
import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import UUID

import pytest
from fakes import settings_snapshot
from feature_rules import feature_rules, without
from readers import default_reader

from rag_api.adapters.rest.deps import request_features, require_feature, require_feature_in_pack
from rag_api.contracts.feedback_review import ReviewListQuery
from rag_api.feedback import detail
from rag_api.feedback.review import _page_query, review_scope
from rag_shared.errors import ApiError
from rag_shared.policy.features import FEATURES
from rag_shared.policy_settings import DEFAULTS
from rag_shared.auth_context import AuthContext
from rag_shared.current_version import KST


def request(rules=None):
    snap = settings_snapshot(active_pack="base", feature_permissions=rules or DEFAULTS["feature_permissions"])
    return SimpleNamespace(state=SimpleNamespace(), app=SimpleNamespace(state=SimpleNamespace(settings_snapshot=snap)))


def ctx(role, dept="FIN"):
    return AuthContext(principal_type="user", user_id=UUID(int=9), status="ACTIVE", role=role, dept_code=dept, active_pack="base",
                       snapshot_at=datetime(2026, 12, 21, tzinfo=UTC))


def status(coro):
    try:
        asyncio.run(coro)
    except ApiError as e:
        return e.http_status
    return 200


@pytest.mark.parametrize("feature", FEATURES)
def test_the_door_and_the_list_for_the_screen_say_the_same(feature):
    """기본값 · 그 일을 뺀 값 · 사원에게 연 값에서 사람마다: 목록에 있으면 403 이 아니고 없으면 403."""
    for rules in (None, without(feature), feature_rules(("EMPLOYEE", "all", [feature]))):
        for who in (ctx("COMPANY_ADMIN", None), ctx("ADMIN", None), ctx("DEPT_MANAGER"), ctx("DEPT_MANAGER", None), ctx("EMPLOYEE"), ctx("GHOST")):
            req = request(rules)
            assert (status(require_feature(feature)(req, who)) != 403) == request_features(req, who).may(feature), (rules, who.role)
    assert status(require_feature(feature)(request(without(feature)), ctx("ADMIN"))) == 403
    assert status(require_feature(feature)(request(without(*FEATURES)), ctx("COMPANY_ADMIN", None))) == 200


def test_review_manager_default_matches_the_documents():
    req = request()
    assert [status(require_feature_in_pack("review_feedback")(req, ctx(r))) for r in ("ADMIN", "DEPT_MANAGER", "COMPANY_ADMIN")] == [200] * 3
    assert status(require_feature("review_feedback")(req, ctx("DEPT_MANAGER", None))) == 503  # 자기 부서까지인데 주 부서 없음
    assert status(require_feature("review_feedback")(req, ctx("DEPT_MANAGER", " "))) == 503


def test_the_question_screen_opens_with_either_of_the_two_jobs():
    ask = require_feature("edit_dept_questions", "edit_public_questions")
    public = feature_rules(("EMPLOYEE", "all", ["edit_public_questions"]), ("DEPT_MANAGER", "own_dept", ["edit_dept_questions"]), ("DEPT_MANAGER", "all", ["edit_public_questions"]))
    assert [status(ask(request(public), who)) for who in (ctx("EMPLOYEE"), ctx("DEPT_MANAGER", None), ctx("NEW_HIRE"))] == [200, 200, 403]
    assert status(ask(request(), ctx("DEPT_MANAGER", None))) == 503  # 할 수 있는 것이 부서 질문뿐인데 주 부서를 모름


def test_the_active_pack_is_checked_after_the_right():
    other = ctx("ADMIN").model_copy(update={"active_pack": "it_service"})
    assert [status(require_feature_in_pack(feature)(request(), other)) for feature in ("review_feedback", "export_golden")] == [503, 503]
    with pytest.raises(ValueError):
        require_feature("feedback_review")


class Conn:
    """붙은 정규 파티션(`audit.partition_ranges`)은 2026 Q4 하나, 신고 상세 조회는 행 없음(404)."""
    kept = [(datetime(2026, 10, 1, tzinfo=KST), datetime(2027, 1, 1, tzinfo=KST))]

    async def fetch(self, sql, *args):
        assert "pg_inherits" in sql and args == ("public.answer_feedback",)
        return [{"lo": lo, "hi": hi} for lo, hi in self.kept]

    async def fetchrow(self, sql, *args):
        self.sql, self.args = sql, args


def test_review_scope_is_each_attached_regular_partition():
    """붙은 정규 파티션마다 `[하한, 상한)` 을 OR 로(가운데 빈 분기 · 마지막 상한 뒤는 빠짐, 앱이 분기 수를 갖지 않음), 없으면 빈 범위."""
    where = asyncio.run(review_scope(Conn(), "all"))
    assert (where.text, where.args) == ("(FALSE OR (f.created_at >= $? AND f.created_at < $?))", tuple(Conn.kept[0]))
    gap = Conn()
    gap.kept = [(datetime(2025, 10, 1, tzinfo=KST), datetime(2026, 1, 1, tzinfo=KST)), Conn.kept[0]]  # 가운데 2026 Q1 ~ Q3 없음
    where = asyncio.run(review_scope(gap, "all"))
    assert where.text.count(" OR (f.created_at >= $? AND f.created_at < $?)") == 2
    assert where.args == (*gap.kept[0], *gap.kept[1])
    empty = Conn()
    empty.kept = []
    assert asyncio.run(review_scope(empty, "all")).text == "(FALSE)"


@pytest.mark.parametrize("rules, role, want", [(None, "ADMIN", None), (None, "DEPT_MANAGER", ["FIN"]), (None, "COMPANY_ADMIN", None),
                                               (feature_rules(("EMPLOYEE", "own_dept", ["review_feedback"]), ("EMPLOYEE", ["PUR"], ["review_feedback"])), "EMPLOYEE", ["FIN", "PUR"]),
                                               (feature_rules(("ADMIN", "own_dept", ["review_feedback"])), "ADMIN", ["FIN"]), (without("review_feedback"), "ADMIN", [])])
def test_the_list_and_the_detail_narrow_to_the_departments_of_the_rules(rules, role, want):
    depts = request_features(request(rules), ctx(role)).depts("review_feedback")
    sql, args = _page_query(ReviewListQuery(), asyncio.run(review_scope(Conn(), depts)))
    conn = Conn()
    with pytest.raises(ApiError):  # 행 없음 → 404
        asyncio.run(detail.load(conn, UUID(int=1), detail.Caller(default_reader(ctx(role)), {}, "t", None, depts, DEFAULTS["feedback_policy"], (), (), split=lambda version: {})))
    for text, values in ((sql, args), (conn.sql, conn.args)):
        assert ("d.dept_owner = ANY($" in text) == (want is not None) and (want is None or want in values)
