"""시험이 쓰는 요청자: 회사가 보기 규칙을 저장하지 않았을 때 볼 수 있는 범위와 함께."""
from rag_shared.auth_context import AuthContext
from rag_shared.policy.document_view import EVERY_DEPT, Group, Reader, Viewer, reader
from rag_shared.policy_settings.document_view_permissions import DEFAULT_DOCUMENT_VIEW_PERMISSIONS
from rag_shared.policy_settings.roles import DEFAULT_ROLES, RolesPolicy


def default_reader(ctx: AuthContext, roles: RolesPolicy = DEFAULT_ROLES) -> Reader:
    return reader(ctx, DEFAULT_DOCUMENT_VIEW_PERMISSIONS, roles)


def sees(depts, grade_a=()) -> Viewer:
    """종류를 가리지 않고 `depts`(None 은 모든 부서)에 열린 문서를 보는 범위."""
    return Viewer((EVERY_DEPT if depts is None else Group(tuple(depts), None),), tuple(grade_a))
