"""`GET /ui/context` 가 화면에 알려 주는 내 역할의 이름과 역할 바꾸기 메뉴. 메뉴는 `/admin/v1/accounts` 의 문과 같은 답이어야 한다."""
from datetime import UTC, datetime

import pytest
from fakes import settings_snapshot
from fastapi.testclient import TestClient
from view_rules import person, with_roles

from rag_api.main import create_app
from rag_shared.auth_context import AuthContext
from rag_shared.policy_settings.account_permissions import AccountPermissions
from rag_shared.policy_settings.roles import RolesPolicy

pytestmark = pytest.mark.usefixtures("open_accounts")

ANONYMOUS = AuthContext(principal_type="anonymous", active_pack="it_service", snapshot_at=datetime.now(UTC))
MADE = RolesPolicy.model_validate(with_roles(PLANNER={"name": "기획", "can": ["edit_permissions"]}, EMPLOYEE={"name": "직원"}))
PLANNERS = AccountPermissions.model_validate({"rules": [{"who": {"roles": ["PLANNER"]}, "roles": ["ADMIN"]}, {"who": {"roles": ["EMPLOYEE"]}, "roles": ["NEW_HIRE"]}]})


def asked(ctx, **settings) -> tuple:
    async def sign_in(_request):
        return ctx
    app = create_app(auth_resolver=sign_in)
    app.state.settings_snapshot, app.state.pool = settings_snapshot(departments={}, **settings), None  # DB 를 읽지 않음
    client = TestClient(app, raise_server_exceptions=False)
    r = client.get("/api/v1/ui/context")
    assert r.status_code == 200, r.text
    seen = r.json()["workflow_capabilities"]["can_change_roles"]
    assert (client.get("/admin/v1/accounts").status_code not in (401, 403)) is seen
    return r.json()["role_name"], seen


@pytest.mark.parametrize("ctx, expected", [
    (person("COMPANY_ADMIN", None), ("전사 관리자", True)), (person("ADMIN", "FIN"), ("시스템 관리자", True)), (person("DEPT_MANAGER", "HR"), ("부서 관리자", True)),
    (person("DEPT_MANAGER", "FIN"), ("부서 관리자", False)), (person("EMPLOYEE", "HR"), ("사원", False)), (ANONYMOUS, (None, False)),
    (person("COMPANY_ADMIN", status="PENDING"), (None, False)), (person("GHOST"), ("GHOST", False)),
])
def test_the_screen_learns_the_name_and_the_menu(ctx, expected):
    assert asked(ctx) == expected


def test_the_menu_follows_the_company_not_the_role_name():
    """이름으로 가르면 틀림: 줄이 있어도 줄 수 있는 역할이 하나도 없으면 메뉴도 없음."""
    company = {"roles": MADE, "account_permissions": PLANNERS}
    assert asked(person("PLANNER"), **company) == ("기획", False)
    assert asked(person("EMPLOYEE"), **company) == ("직원", True)
    assert asked(person("DEPT_MANAGER", "HR"), **company) == ("부서 관리자", False)


def test_default_account_permissions_hand_accounts_to_hr_and_keep_first_chief():
    """결정 18(12-31 사용자, #237 검토 4): 기본값에서 시스템 관리자는 전사 관리자가 있으면 역할 변경 불가, 0명일 때만 첫 전사 관리자 1명 지정. 인사팀장은 3역할만."""
    from rag_shared.policy_settings.account_permissions import ACTIONS, DEFAULT_ACCOUNT_PERMISSIONS, reach
    from rag_shared.policy_settings.roles import DEFAULT_ROLES

    admin, hr_mgr, chief = person("ADMIN", "HR"), person("DEPT_MANAGER", "HR"), person("COMPANY_ADMIN", "EXEC")
    assert reach(admin, DEFAULT_ROLES, DEFAULT_ACCOUNT_PERMISSIONS, chiefs=1).take(*ACTIONS) == frozenset()
    assert not reach(admin, DEFAULT_ROLES, DEFAULT_ACCOUNT_PERMISSIONS, chiefs=1).allows("EMPLOYEE", "DEPT_MANAGER")
    assert reach(admin, DEFAULT_ROLES, DEFAULT_ACCOUNT_PERMISSIONS, chiefs=0).allows("EMPLOYEE", "COMPANY_ADMIN")
    hr = reach(hr_mgr, DEFAULT_ROLES, DEFAULT_ACCOUNT_PERMISSIONS, chiefs=1)
    assert hr.shared == frozenset({"EMPLOYEE", "NEW_HIRE", "DEPT_MANAGER"})
    assert hr.allows("EMPLOYEE", "DEPT_MANAGER") and not hr.allows("EMPLOYEE", "ADMIN") and not hr.allows("ADMIN", "EMPLOYEE")
    assert reach(chief, DEFAULT_ROLES, DEFAULT_ACCOUNT_PERMISSIONS, chiefs=1).allows("EMPLOYEE", "ADMIN")


def test_ui_context_can_change_roles_checks_chiefs_count_only_when_needed():
    """검토 5 P2: 전사 관리자가 있으면 시스템 관리자에게 can_change_roles=False, 0명이면 True.
    인사팀장 · 전사 관리자 · 사원은 DB 조회 없이 결정."""
    class _Conn:
        def __init__(self, chiefs, calls):
            self.chiefs, self.calls = chiefs, calls

        async def fetchval(self, *_args):
            self.calls.append(1)
            return self.chiefs

    class _Pool:
        def __init__(self, chiefs):
            self.chiefs, self.calls = chiefs, []

        def acquire(self):
            conn = _Conn(self.chiefs, self.calls)

            class _CM:
                async def __aenter__(self):
                    return conn

                async def __aexit__(self, *_exc):
                    return False
            return _CM()

    def ask(ctx, pool):
        async def sign_in(_request):
            return ctx
        app = create_app(auth_resolver=sign_in)
        app.state.settings_snapshot, app.state.pool = settings_snapshot(departments={}), pool
        r = TestClient(app, raise_server_exceptions=False).get("/api/v1/ui/context")
        assert r.status_code == 200, r.text
        return r.json()["workflow_capabilities"]["can_change_roles"]

    p1 = _Pool(chiefs=1)
    assert ask(person("ADMIN", "HR"), p1) is False and len(p1.calls) == 1
    p0 = _Pool(chiefs=0)
    assert ask(person("ADMIN", "HR"), p0) is True and len(p0.calls) == 1
    p_unused = _Pool(chiefs=1)
    assert ask(person("DEPT_MANAGER", "HR"), p_unused) is True and len(p_unused.calls) == 0
    assert ask(person("COMPANY_ADMIN", "EXEC"), p_unused) is True and len(p_unused.calls) == 0
    assert ask(person("EMPLOYEE", "HR"), p_unused) is False and len(p_unused.calls) == 0
