"""계정 찾기와 바꾸기 REST 서브 라우터(`/admin/v1/accounts*`, 8경로)."""
from collections.abc import Awaitable, Callable
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response

from rag_api.accounts import changes, dept_access, frame, people
from rag_api.accounts.contracts import AccountItem, AccountListResponse, AccountQuery, DeactivateRequest, DeptGrantRequest, EndDateRequest, ExtraDeptsRequest, ReactivateRequest, RoleChangeRequest
from rag_api.adapters.rest.deps import _PRIVATE_NO_STORE, _PRIVATE_NO_STORE_HEADERS, _REASON_400, pii_policy, require_trusted_active
from rag_api.auth.context import AuthContext
from rag_api.contracts.common import trace_id
from rag_api.contracts.documents_admin import OptionalReasonRequest
from rag_shared.audit import client_ip
from rag_shared.errors import ACCOUNT_403, error_responses
from rag_shared.policy_settings import request_policy, role_policy
from rag_shared.policy_settings.account_permissions import CHANGE_ROLE, DEACTIVATE, GRANT_DEPT, REACTIVATE, SET_END_DATE, SET_EXTRA_DEPTS, AccountAction, changes_any

_403 = ACCOUNT_403 + " · ROLE_REQUIRED: "
_EXTRA_A = ", 겸직으로 다른 부서 A급이 새로 열리거나 더 오래 열리는데 그 일(`open_extra_a`)이 없음(detail.reason = OPENS_EXTRA_A, detail.depts)"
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


def _changer(action: AccountAction) -> Callable[..., Awaitable[frame.Asked]]:
    async def dependency(request: Request, user_id: UUID, asker: Asker) -> frame.Asked:
        """본문을 읽기 전에 막음. 막힌 것은 감사에 남김."""
        asked = frame.Asked(request.app.state.pool, user_id, action, frame.Caller(asker.ctx, trace_id(request), client_ip(request), pii_policy(request)))
        if not changes_any(asker.ctx, asker.roles, asker.rules, action):
            raise frame.refused(asked)
        return asked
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
    "앞이나 뒤의 역할을 주고 거둘 수 없음" + _EXTRA_A, "없거나 승인되지 않은 계정",
    f"OWN_ROLE(자기 역할) · {_LAST} · HAS_END_DATE(첫 전사 관리자로 종료일이 있는 사람을) · HAS_EXTRA_DEPTS · HAS_DEPT_GRANTS(겸직이나 한시 열람이 있는 사람을 시스템 관리자로)", "없는 역할"))
async def put_account_role(body: RoleChangeRequest, asked: Annotated[frame.Asked, Depends(_changer(CHANGE_ROLE))]) -> AccountItem:
    return await changes.change_role(asked, body)


@router.put("/accounts/{user_id}/access-end-date", summary="계정의 이용 종료일 정하기 · 늦추기 · 비우기", responses=_answers(
    "이 역할의 계정의 종료일을 바꿀 수 없음" + _EXTRA_A, "없거나 승인되지 않은 계정", f"OWN_ACCOUNT(자기 계정) · {_LAST}", "없는 날짜"))
async def put_access_end_date(body: EndDateRequest, asked: Annotated[frame.Asked, Depends(_changer(SET_END_DATE))]) -> AccountItem:
    return await changes.set_end_date(asked, body)


@router.post("/accounts/{user_id}/deactivate", summary="계정을 그 자리에서 끄기(꺼진 계정이면 까닭 고치기)", responses=_answers(
    "이 역할의 계정을 끌 수 없음", "없거나 승인된 적이 없는 계정",
    f"OWN_ACCOUNT(자기 계정) · {_LAST} · ACCOUNT_LOCKED(일시 잠금 계정은 잠금 해제로만 변경) · LOCK_STATE_UNVERIFIED(일시 잠금 원장을 확인할 수 없어 보류) · PURGE_IN_PROGRESS(퇴사자 정보 삭제가 진행 중)", "없는 까닭"))
async def post_deactivate(request: Request, body: DeactivateRequest, asked: Annotated[frame.Asked, Depends(_changer(DEACTIVATE))]) -> AccountItem:
    return await changes.deactivate(asked, body, getattr(request.app.state, "managed_account_pool", None))


@router.post("/accounts/{user_id}/reactivate", summary="꺼진 계정 되살리기", responses=_answers(
    "이 역할의 계정을 되살릴 수 없음" + _EXTRA_A, "없거나 꺼지지 않은 계정",
    "ACCOUNT_LOCKED(일시 잠금 계정은 잠금 해제로만 복구) · LOCK_STATE_UNVERIFIED(일시 잠금 원장을 확인할 수 없어 보류) · PURGE_IN_PROGRESS(퇴사자 정보 삭제가 진행 중)", "지난 날짜"))
async def post_reactivate(request: Request, body: ReactivateRequest, asked: Annotated[frame.Asked, Depends(_changer(REACTIVATE))]) -> AccountItem:
    return await changes.reactivate(asked, body, getattr(request.app.state, "managed_account_pool", None))


@router.patch("/accounts/{user_id}/extra-depts", summary="겸직 부서 더하고 빼기(꺼진 계정에서는 빼기만)", responses=_answers(
    "이 역할의 계정의 겸직을 바꿀 수 없음" + _EXTRA_A, "없거나 승인되지 않은 계정",
    "OWN_ACCOUNT(자기 계정) · SYSTEM_ADMIN(시스템 관리자는 겸직할 수 없음) · ACCOUNT_EXPIRED(종료일이 지난 계정에는 빼기만) · HOLD_DEPT(자동 분류 보류 부서에는 부여 불가)",
    "없거나 폐지된 부서, 주 부서, 둘 다 비었거나 양쪽에 적힌 부서"))
async def patch_extra_depts(request: Request, body: ExtraDeptsRequest, asked: Annotated[frame.Asked, Depends(_changer(SET_EXTRA_DEPTS))]) -> AccountItem:
    return await dept_access.set_extra_depts(asked, body, getattr(request.app.state, "managed_account_pool", None))


@router.post("/accounts/{user_id}/dept-grants", summary="다른 부서의 B급을 정한 날까지 열기", responses=_answers(
    "이 역할의 계정에 한시 열람을 줄 수 없음", "없거나 승인되지 않은 계정",
    "OWN_ACCOUNT(자기 계정) · SYSTEM_ADMIN(시스템 관리자는 받을 수 없음) · ALREADY_OPEN(주 부서나 겸직 부서이거나 기간이 겹치는 한시 열람이 있음) · HOLD_DEPT(자동 분류 보류 부서에는 부여 불가)",
    "없거나 폐지된 부서, 지난 시작일, 시작보다 앞서거나 너무 먼 끝날"))
async def post_dept_grant(body: DeptGrantRequest, asked: Annotated[frame.Asked, Depends(_changer(GRANT_DEPT))]) -> AccountItem:
    return await dept_access.grant_dept(asked, body)


@router.post("/accounts/{user_id}/dept-grants/{grant_id}/revoke", summary="한시 열람 거두기(꺼진 계정의 것도)", responses=_answers(
    "이 역할의 계정의 한시 열람을 거둘 수 없음", "없거나 승인된 적이 없는 계정, 또는 그 사람의 것이 아닌 한시 열람", "OWN_ACCOUNT(자기 계정)", "글이 아닌 까닭"))
async def post_dept_grant_revoke(request: Request, grant_id: UUID, body: OptionalReasonRequest, asked: Annotated[frame.Asked, Depends(_changer(GRANT_DEPT))]) -> AccountItem:
    return await dept_access.revoke_dept(asked, grant_id, body, getattr(request.app.state, "managed_account_pool", None))
