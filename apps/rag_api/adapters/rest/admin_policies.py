"""정책 설정 관리 REST 서브 라우터(`/admin/v1/settings/policies`, 2경로, 정책 설정화 계획 0.3). 정책을 고치는 권한은 `ADMIN`(①)."""
from typing import Annotated

from fastapi import APIRouter, Path, Request, Response

from rag_api.adapters.rest.deps import DocAdmin, _DOC_ADMIN_ONLY_403, _PRIVATE_NO_STORE, _PRIVATE_NO_STORE_HEADERS, _REASON_400, pii_block
from rag_api.contracts.common import PgText, trace_id
from rag_api.contracts.policies import PolicyListResponse, PolicyUpdateRequest, PolicyUpdateResponse
from rag_api.settings import policies
from rag_shared.audit import client_ip
from rag_shared.auth_context import pin_settings_snapshot
from rag_shared.errors import error_responses

router = APIRouter()
PolicyKeyPath = Annotated[PgText, Path(min_length=1, max_length=64)]


@router.get("/settings/policies", summary="정책 설정 조회",
            responses={
                200: {"headers": _PRIVATE_NO_STORE_HEADERS},
                **error_responses({401: None, 403: _DOC_ADMIN_ONLY_403, 500: None, 503: None}),
            })
async def get_policies(request: Request, response: Response, ctx: DocAdmin) -> PolicyListResponse:
    result = await policies.list_policies(request.app.state.pool, pin_settings_snapshot(request))
    response.headers["Cache-Control"] = _PRIVATE_NO_STORE
    return result


@router.put("/settings/policies/{key}", summary="정책 설정 고치기", response_model_exclude_unset=True,
            responses={
                200: {"headers": _PRIVATE_NO_STORE_HEADERS},
                **error_responses({
                    400: _REASON_400, 401: None, 403: _DOC_ADMIN_ONLY_403,
                    404: "NOT_FOUND: 고칠 수 있는 정책 설정 키가 아님(active_packs · pack_gate_mode · public_ojt_questions 포함)",
                    409: "CONFLICT: detail.reason = VERSION_MISMATCH(판이 다름) · SETTING_MOVED(이름이 바뀐 설정, 새 이름은 detail.moved_to)",
                    413: None,
                    422: "VALIDATION_FAILED: 입력 형식이 틀리거나 이 키에 넣을 수 없는 값(error.field)",
                    500: None,
                    503: "SERVICE_UNAVAILABLE: DB 장애 또는 정책 변경을 기록할 감사 설정이 아직 서버 DB 에 없음",
                }),
            })
async def put_policy(request: Request, response: Response, key: PolicyKeyPath, body: PolicyUpdateRequest,
                     ctx: DocAdmin) -> PolicyUpdateResponse:
    result = await policies.update_policy(request.app, key, body, ctx, trace_id(request), ip=client_ip(request),
                                         pii_block=pii_block(request))
    response.headers["Cache-Control"] = _PRIVATE_NO_STORE
    return result
