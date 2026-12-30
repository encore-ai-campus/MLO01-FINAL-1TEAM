"""정책 설정 관리 REST 서브 라우터(`/admin/v1/settings/policies`, 2경로, 정책 설정화 계획 0.3). 누가 고치는지는 키마다 다름(`policies.may_edit`): 권한 설정은 `edit_permissions` 가 있는 역할, 역할은 전사 관리자, 나머지는 `edit_settings` 를 받은 사람."""
from typing import Annotated

from fastapi import APIRouter, Depends, Path, Request, Response

from rag_api.adapters.rest.deps import _PRIVATE_NO_STORE, _PRIVATE_NO_STORE_HEADERS, _REASON_400, pii_block, require_trusted_active
from rag_api.auth.context import AuthContext
from rag_api.contracts.common import ApiError, PgText, trace_id
from rag_api.contracts.policies import PolicyListResponse, PolicyUpdateRequest, PolicyUpdateResponse
from rag_api.settings import policies
from rag_shared.audit import client_ip
from rag_shared.auth_context import pin_settings_snapshot
from rag_shared.errors import error_responses
from rag_shared.policy_settings import request_features

router = APIRouter()
PolicyKeyPath = Annotated[PgText, Path(min_length=1, max_length=64)]
_403 = "ACCOUNT_PENDING: 승인 전 계정 · ACCOUNT_REJECTED: 거절된 계정 · ACCOUNT_INACTIVE: 막힌 계정 · ROLE_REQUIRED: "


async def _policy_reader(request: Request, ctx: Annotated[AuthContext, Depends(require_trusted_active)]) -> list[str]:
    """이 사람에게 보일 설정."""
    keys = policies.shown_keys(policies.jobs(request_features(request, ctx)))
    if not keys:
        raise ApiError(403, "ROLE_REQUIRED", "설정을 볼 권한이 필요합니다.")
    return keys


async def _policy_editor(request: Request, key: PolicyKeyPath, ctx: Annotated[AuthContext, Depends(require_trusted_active)]) -> AuthContext:
    if not policies.may_edit(ctx, policies.jobs(request_features(request, ctx)), key):
        raise policies.not_editable()
    return ctx


@router.get("/settings/policies", summary="정책 설정 조회",
            responses={
                200: {"headers": _PRIVATE_NO_STORE_HEADERS},
                **error_responses({401: None, 403: _403 + "설정을 볼 권한 필요", 500: None, 503: None}),
            })
async def get_policies(request: Request, response: Response, keys: Annotated[list[str], Depends(_policy_reader)]) -> PolicyListResponse:
    result = await policies.list_policies(request.app.state.pool, pin_settings_snapshot(request), keys)
    response.headers["Cache-Control"] = _PRIVATE_NO_STORE
    return result


@router.put("/settings/policies/{key}", summary="정책 설정 고치기", response_model_exclude_unset=True,
            responses={
                200: {"headers": _PRIVATE_NO_STORE_HEADERS},
                **error_responses({
                    400: _REASON_400, 401: None, 403: _403 + "이 설정을 고칠 권한 필요",
                    404: "NOT_FOUND: 고칠 수 있는 정책 설정 키가 아님(active_packs · pack_gate_mode · public_ojt_questions 포함)",
                    409: "CONFLICT: detail.reason = VERSION_MISMATCH(판이 다름) · SETTING_MOVED(이름이 바뀐 설정, 새 이름은 detail.moved_to) · "
                         "ROLE_IN_USE(빼려는 역할을 계정이나 다른 설정이 씀, 사람 수와 설정 이름은 detail.roles)",
                    413: None,
                    422: "VALIDATION_FAILED: 입력 형식이 틀리거나 이 키에 넣을 수 없는 값(error.field)",
                    500: None,
                    503: "SERVICE_UNAVAILABLE: DB 장애 또는 정책 변경을 기록할 감사 설정이 아직 서버 DB 에 없음",
                }),
            })
async def put_policy(request: Request, response: Response, key: PolicyKeyPath, body: PolicyUpdateRequest,
                     ctx: Annotated[AuthContext, Depends(_policy_editor)]) -> PolicyUpdateResponse:
    result = await policies.update_policy(request.app, key, body, ctx, trace_id(request), ip=client_ip(request),
                                         pii_block=pii_block(request))
    response.headers["Cache-Control"] = _PRIVATE_NO_STORE
    return result
