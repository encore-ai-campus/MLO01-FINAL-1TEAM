"""역할 바꾸기 REST 서브 라우터(`/admin/v1/accounts*`, 2경로)."""
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response

from rag_api.account_roles import service
from rag_api.account_roles.contracts import AccountItem, AccountListResponse, AccountQuery, RoleChangeRequest
from rag_api.adapters.rest.deps import _PRIVATE_NO_STORE, _PRIVATE_NO_STORE_HEADERS, _REASON_400, pii_block, require_trusted_active
from rag_api.auth.context import AuthContext
from rag_api.contracts.common import trace_id
from rag_shared.audit import client_ip
from rag_shared.errors import error_responses
from rag_shared.policy_settings import request_policy, role_policy
from rag_shared.policy_settings.account_permissions import reach

router = APIRouter()
_403 = "ACCOUNT_PENDING: 승인 전 계정 · ACCOUNT_REJECTED: 거절된 계정 · ACCOUNT_INACTIVE: 막힌 계정 · ROLE_REQUIRED: "


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = _PRIVATE_NO_STORE


def _none_at_all(request: Request, ctx: AuthContext) -> bool:
    """고정한 설정으로 보아 바꿀 수 있는 역할이 하나도 없는지. 전사 관리자가 없을 때만 열리는 길은 열린 것으로 치고, 정확한 판정은 서비스가 DB 를 읽고 함."""
    return not reach(ctx, role_policy(request), request_policy(request, "account_permissions"), chiefs=0).take


async def _reader(request: Request, ctx: Annotated[AuthContext, Depends(require_trusted_active)]) -> AuthContext:
    if _none_at_all(request, ctx):
        raise service.not_allowed()
    return ctx


async def _changer(request: Request, user_id: UUID, ctx: Annotated[AuthContext, Depends(require_trusted_active)]) -> service.Caller:
    """본문을 읽기 전에 막음. 막힌 것은 감사에 남김."""
    caller = service.Caller(ctx, trace_id(request), client_ip(request), pii_block(request))
    if _none_at_all(request, ctx):
        raise service.refused(request.app.state.pool, caller, user_id, None, None)
    return caller


@router.get("/accounts", summary="역할을 바꿀 수 있는 계정 찾기", dependencies=[Depends(_no_store)],
            responses={200: {"headers": _PRIVATE_NO_STORE_HEADERS},
                       **error_responses({401: None, 403: _403 + "바꿀 수 있는 역할이 하나도 없음", 422: None, 500: None, 503: None})})
async def get_accounts(request: Request, query: Annotated[AccountQuery, Query()], ctx: Annotated[AuthContext, Depends(_reader)]) -> AccountListResponse:
    return await service.list_accounts(request.app.state.pool, query, ctx, role_policy(request), request_policy(request, "account_permissions"))


@router.put("/accounts/{user_id}/role", summary="계정의 역할 바꾸기", dependencies=[Depends(_no_store)],
            responses={200: {"headers": _PRIVATE_NO_STORE_HEADERS},
                       **error_responses({
                           400: _REASON_400, 401: None, 403: _403 + "앞이나 뒤의 역할을 주고 거둘 수 없음", 404: "NOT_FOUND: 없거나 승인되지 않은 계정",
                           409: "CONFLICT: detail.reason = OWN_ROLE(자기 역할) · LAST_HOLDER(마지막 전사 관리자나 시스템 관리자) · HAS_EXTRA_DEPTS(겸직이 있는 사람을 시스템 관리자로)",
                           413: None, 422: "VALIDATION_FAILED: 입력 형식이 틀리거나 없는 역할(error.field)", 500: None, 503: None})})
async def put_account_role(request: Request, user_id: UUID, body: RoleChangeRequest, caller: Annotated[service.Caller, Depends(_changer)]) -> AccountItem:
    return await service.change_role(request.app.state.pool, user_id, body, caller)
