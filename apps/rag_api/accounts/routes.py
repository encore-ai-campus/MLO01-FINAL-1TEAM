"""계정 찾기와 바꾸기 REST 서브 라우터(`/admin/v1/accounts*`, 4경로)."""
from collections.abc import Awaitable, Callable
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response

from rag_api.accounts import changes, people
from rag_api.accounts.contracts import AccountItem, AccountListResponse, AccountQuery, EndDateRequest, ReactivateRequest, RoleChangeRequest
from rag_api.adapters.rest.deps import _PRIVATE_NO_STORE, _PRIVATE_NO_STORE_HEADERS, _REASON_400, pii_block, require_trusted_active
from rag_api.auth.context import AuthContext
from rag_api.contracts.common import trace_id
from rag_shared.audit import client_ip
from rag_shared.errors import ACCOUNT_403, error_responses
from rag_shared.policy_settings import request_policy, role_policy
from rag_shared.policy_settings.account_permissions import CHANGE_ROLE, REACTIVATE, SET_END_DATE, AccountAction, changes_any

_403 = ACCOUNT_403 + " · ROLE_REQUIRED: "
_LAST = "LAST_HOLDER(종료일 없이 남는 전사 관리자나 시스템 관리자가 없게 됨)"


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = _PRIVATE_NO_STORE


router = APIRouter(dependencies=[Depends(_no_store)])


def _asker(request: Request, ctx: Annotated[AuthContext, Depends(require_trusted_active)]) -> people.Asker:
    return people.Asker(ctx, role_policy(request), request_policy(request, "account_permissions"),
                        getattr(request.app.state, "managed_account_pool", None))


Asker = Annotated[people.Asker, Depends(_asker)]


async def _reader(asker: Asker) -> people.Asker:
    if not changes_any(asker.ctx, asker.roles, asker.rules):
        raise people.not_allowed()
    return asker


def _changer(action: AccountAction) -> Callable[..., Awaitable[changes.Caller]]:
    async def dependency(request: Request, user_id: UUID, asker: Asker) -> changes.Caller:
        """본문을 읽기 전에 막음. 막힌 것은 감사에 남김."""
        caller = changes.Caller(asker.ctx, trace_id(request), client_ip(request), pii_block(request), asker.managed_pool)
        if not changes_any(asker.ctx, asker.roles, asker.rules, action):
            raise changes.refused(request.app.state.pool, caller, user_id, action)
        return caller
    return dependency


def _answers(forbidden: str, missing: str, conflict: str | None, invalid: str) -> dict:
    return {200: {"headers": _PRIVATE_NO_STORE_HEADERS},
            **error_responses({400: _REASON_400, 401: None, 403: _403 + forbidden, 404: f"NOT_FOUND: {missing}",
                               **({409: f"CONFLICT: detail.reason = {conflict}"} if conflict else {}),
                               413: None, 422: f"VALIDATION_FAILED: 입력 형식이 틀리거나 {invalid}(error.field)", 500: None, 503: None})}


@router.get("/accounts", summary="다룰 수 있는 계정 찾기",
            responses={200: {"headers": _PRIVATE_NO_STORE_HEADERS},
                       **error_responses({401: None, 403: _403 + "할 수 있는 일이 하나도 없음", 422: None, 500: None, 503: None})})
async def get_accounts(request: Request, query: Annotated[AccountQuery, Query()], asker: Annotated[people.Asker, Depends(_reader)]) -> AccountListResponse:
    return await people.list_accounts(request.app.state.pool, query, asker)


@router.put("/accounts/{user_id}/role", summary="계정의 역할 바꾸기", responses=_answers(
    "앞이나 뒤의 역할을 주고 거둘 수 없음", "없거나 승인되지 않은 계정",
    f"OWN_ROLE(자기 역할) · {_LAST} · HAS_END_DATE(첫 전사 관리자로 종료일이 있는 사람을) · HAS_EXTRA_DEPTS(겸직이 있는 사람을 시스템 관리자로)", "없는 역할"))
async def put_account_role(request: Request, user_id: UUID, body: RoleChangeRequest, caller: Annotated[changes.Caller, Depends(_changer(CHANGE_ROLE))]) -> AccountItem:
    return await changes.change_role(request.app.state.pool, user_id, body, caller)


@router.put("/accounts/{user_id}/access-end-date", summary="계정의 이용 종료일 정하기 · 늦추기 · 비우기", responses=_answers(
    "이 역할의 계정의 종료일을 바꿀 수 없음", "없거나 승인되지 않은 계정", f"OWN_ACCOUNT(자기 계정) · {_LAST}", "없는 날짜"))
async def put_access_end_date(request: Request, user_id: UUID, body: EndDateRequest, caller: Annotated[changes.Caller, Depends(_changer(SET_END_DATE))]) -> AccountItem:
    return await changes.set_end_date(request.app.state.pool, user_id, body, caller)


@router.post("/accounts/{user_id}/reactivate", summary="꺼진 계정 되살리기", responses=_answers(
    "이 역할의 계정을 되살릴 수 없음", "없거나 꺼지지 않은 계정",
    "ACCOUNT_LOCKED(일시 잠금 계정은 잠금 해제로만 복구) · LOCK_STATE_UNVERIFIED(일시 잠금 원장을 확인할 수 없어 보류) · PURGE_IN_PROGRESS(퇴사자 정보 삭제가 진행 중)", "지난 날짜"))
async def post_reactivate(request: Request, user_id: UUID, body: ReactivateRequest, caller: Annotated[changes.Caller, Depends(_changer(REACTIVATE))]) -> AccountItem:
    return await changes.reactivate(request.app.state.pool, user_id, body, caller)
