"""LOCAL account provisioning. The DB role can execute only the reviewed operations."""
import json
from secrets import token_urlsafe
from typing import Literal
from uuid import UUID

import asyncpg
from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from rag_api.auth.routes import current_account, same_origin
from rag_shared.auth_context import unauthenticated
from rag_shared.errors import ApiError

router = APIRouter(prefix="/api/v1/auth/applications")


class Registration(BaseModel):
    model_config = ConfigDict(extra="forbid")
    identifier: str = Field(pattern=r"^[a-z0-9._-]{1,64}$")
    name: str = Field(min_length=1, max_length=64)


class Approval(BaseModel):
    model_config = ConfigDict(extra="forbid")
    dept_code: str = Field(min_length=1, max_length=32)
    role: Literal["employee", "new_hire"]


async def payload(request, model):
    same_origin(request)
    if request.headers.get("content-type", "").partition(";")[0].lower() != "application/json":
        raise ApiError(400, "INVALID_INPUT", "입력 항목을 확인해 주세요.")
    try:
        return model.model_validate_json(await request.body())
    except ValidationError:
        raise ApiError(400, "INVALID_INPUT", "입력 항목을 확인해 주세요.") from None


async def staff(request, role):
    account = await current_account(request)
    if not account:
        raise unauthenticated()
    if account["role"] != role:
        raise ApiError(403, "FORBIDDEN", "이 작업을 수행할 권한이 없습니다.")
    return account["user_id"]


async def execute(request, statement, *args):
    try:
        result = await request.app.state.account_pool.fetchval(statement, *args)
    except asyncpg.InsufficientPrivilegeError:
        raise ApiError(403, "FORBIDDEN", "이 작업을 수행할 권한이 없습니다.") from None
    except asyncpg.InvalidParameterValueError:
        raise ApiError(400, "INVALID_INPUT", "입력 항목을 확인해 주세요.") from None
    except asyncpg.UniqueViolationError as error:
        if error.constraint_name != "user_account_login_id_key":
            raise
        raise ApiError(409, "LOGIN_ID_EXISTS", "이미 사용 중인 아이디입니다.") from None
    return json.loads(result) if result is not None else None


def require_account_writes(request):
    if not request.app.state.account_writes_enabled:
        raise ApiError(409, "ACCOUNT_POLICY_PENDING", "최초 자격증명 및 계정 활성화 정책을 검토 중입니다.")


@router.post("", status_code=201)
async def register(request: Request, response: Response):
    actor = await staff(request, "dept_manager")
    data = await payload(request, Registration)
    if not data.name.strip() or "\x00" in data.name:
        raise ApiError(400, "INVALID_INPUT", "이름을 확인해 주세요.")
    require_account_writes(request)
    secret = token_urlsafe(24)
    result = await execute(request, "SELECT upmutok_accounts.register($1,$2,$3,$4,$5)",
                           actor, data.identifier, data.name, secret, request.client.host)
    response.headers["Cache-Control"] = "no-store"
    return {**result, "initial_password": secret}


@router.get("")
async def pending(request: Request, response: Response):
    actor = await staff(request, "admin")
    response.headers["Cache-Control"] = "no-store"
    return {"applications": await execute(request, "SELECT upmutok_accounts.pending($1)", actor)}


@router.post("/{user_id}/approve")
async def approve(user_id: UUID, request: Request, response: Response):
    actor = await staff(request, "admin")
    data = await payload(request, Approval)
    if "\x00" in data.dept_code:
        raise ApiError(400, "INVALID_INPUT", "부서를 확인해 주세요.")
    require_account_writes(request)
    result = await execute(request, "SELECT upmutok_accounts.approve($1,$2,$3,$4,$5)",
                           actor, user_id, data.dept_code, data.role, request.client.host)
    if result is None:
        raise ApiError(409, "APPROVAL_NOT_AVAILABLE", "대기 계정과 활성 부서를 다시 확인해 주세요.")
    response.headers["Cache-Control"] = "no-store"
    return result
