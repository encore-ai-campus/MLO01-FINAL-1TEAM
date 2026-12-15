"""LOCAL account provisioning. The DB role can execute only the reviewed operations."""
import json
from secrets import token_urlsafe
from typing import Literal
from uuid import UUID

import asyncpg
import bcrypt
from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.concurrency import run_in_threadpool

from rag_api.auth.login import digest, throttled
from rag_api.auth.routes import can_approve_applications, current_account, same_origin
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
    role: Literal["employee", "new_hire", "admin", "dept_manager"]


async def payload(request, model):
    same_origin(request)
    if request.headers.get("content-type", "").partition(";")[0].lower() != "application/json":
        raise ApiError(400, "INVALID_INPUT", "입력 항목을 확인해 주세요.")
    try:
        return model.model_validate_json(await request.body())
    except ValidationError:
        raise ApiError(400, "INVALID_INPUT", "입력 항목을 확인해 주세요.") from None


async def staff(request, *roles, approval=False):
    account = await current_account(request)
    if not account:
        raise unauthenticated()
    if account["role"] not in roles or (approval and not can_approve_applications(account)):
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
    result = await execute(request, "SELECT upmutok_accounts.register($1,$2,$3,$4)",
                           actor, data.identifier, data.name, request.client.host)
    response.headers["Cache-Control"] = "no-store"
    return result


@router.get("")
async def pending(request: Request, response: Response):
    actor = await staff(request, "admin", "dept_manager", approval=True)
    response.headers["Cache-Control"] = "no-store"
    return {"applications": await execute(request, "SELECT upmutok_accounts.pending($1)", actor)}


@router.post("/{user_id}/approve")
async def approve(user_id: UUID, request: Request, response: Response):
    actor = await staff(request, "admin", "dept_manager", approval=True)
    data = await payload(request, Approval)
    if "\x00" in data.dept_code:
        raise ApiError(400, "INVALID_INPUT", "부서를 확인해 주세요.")
    require_account_writes(request)
    result = await execute(request, "SELECT upmutok_accounts.approve($1,$2,$3,$4,$5)",
                           actor, user_id, data.dept_code, data.role, request.client.host)
    response.headers["Cache-Control"] = "no-store"
    return application_result(result)


class Review(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: Literal["request_revision", "reject"]
    reason: str = Field(min_length=1, max_length=200)


def application_result(result):
    if result is None:
        raise ApiError(409, "APPROVAL_NOT_AVAILABLE", "이미 처리되었거나 처리할 수 없는 신청입니다.")
    if result["status"] == "role_required":
        raise ApiError(403, "ROLE_REQUIRED", "직원과 신입 계정의 가입 신청만 처리할 수 있습니다.")
    return result


@router.post("/{user_id}/review")
async def review(user_id: UUID, request: Request, response: Response):
    actor = await staff(request, "admin", "dept_manager", approval=True)
    data = await payload(request, Review)
    if not data.reason.strip() or "\x00" in data.reason:
        raise ApiError(400, "INVALID_INPUT", "신청 처리 사유를 확인해 주세요.")
    require_account_writes(request)
    result = await execute(request, "SELECT upmutok_accounts.review_application($1,$2,$3,$4,$5)",
                           actor, user_id, data.decision, data.reason.strip(), request.client.host)
    response.headers["Cache-Control"] = "no-store"
    return application_result(result)


class SetupToken(BaseModel):
    model_config = ConfigDict(extra="forbid")
    token: str = Field(pattern=r"^[A-Za-z0-9_-]{43}$")


class SetupPassword(SetupToken):
    password: str = Field(max_length=72)
    confirmation: str = Field(max_length=72)


@router.get("/password-setup")
async def setup_links(request: Request, response: Response):
    actor = await staff(request, "dept_manager", "admin")
    require_account_writes(request)
    response.headers["Cache-Control"] = "no-store"
    return {"accounts": await execute(request, "SELECT upmutok_accounts.setup_list($1)", actor)}


async def issue(request, response, user_id, *, reissue):
    actor = await staff(request, "dept_manager", "admin")
    same_origin(request)
    require_account_writes(request)
    token = token_urlsafe(32)
    result = await execute(request, "SELECT upmutok_accounts.setup_issue($1,$2,$3,$4)",
                           actor, user_id, digest(token), reissue)
    if result["status"] == "throttled":
        raise throttled(60)
    if result["status"] != "issued":
        raise ApiError(409, "LINK_STATE_CHANGED", "발급 상태가 바뀌었습니다. 목록을 다시 확인해 주세요.")
    response.headers["Cache-Control"] = "no-store"
    return {**result, "token": token}


@router.post("/{user_id}/password-setup", status_code=201)
async def issue_link(user_id: UUID, request: Request, response: Response):
    return await issue(request, response, user_id, reissue=False)


@router.post("/{user_id}/password-setup/reissue", status_code=201)
async def reissue_link(user_id: UUID, request: Request, response: Response):
    return await issue(request, response, user_id, reissue=True)


async def limit_setup_requests(request):
    same_origin(request)
    require_account_writes(request)
    allowed = await request.app.state.account_pool.fetchval(
        "SELECT upmutok_accounts.setup_limit($1::text::inet)", request.client.host,
    )
    if not allowed:
        raise throttled(60)


async def token_result(request, token, password_hash=None):
    return await execute(request, "SELECT upmutok_accounts.setup_token($1,$2)", digest(token), password_hash)


@router.post("/password-setup/verify")
async def verify_link(request: Request, response: Response):
    await limit_setup_requests(request)
    data = await payload(request, SetupToken)
    result = await token_result(request, data.token)
    response.headers["Cache-Control"] = "no-store"
    if result["status"] == "valid":
        result["min_length"] = request.app.state.setup_password_min_length
    return result


@router.post("/password-setup/complete")
async def complete_setup(request: Request, response: Response):
    await limit_setup_requests(request)
    data = await payload(request, SetupPassword)
    response.headers["Cache-Control"] = "no-store"
    result = await token_result(request, data.token)
    if result["status"] != "valid":
        return result
    if data.password != data.confirmation:
        raise ApiError(400, "PASSWORD_MISMATCH", "두 비밀번호가 일치하지 않습니다.")
    encoded = data.password.encode("utf-8")
    if (data.password == data.token or len(data.password) < request.app.state.setup_password_min_length or len(encoded) > 72
            or "\x00" in data.password or not data.password.strip()):
        raise ApiError(400, "PASSWORD_POLICY", "비밀번호 조건을 확인해 주세요.")
    verifier = await run_in_threadpool(bcrypt.hashpw, encoded, bcrypt.gensalt(rounds=12, prefix=b"2a"))
    return await token_result(request, data.token, verifier.decode("ascii"))
