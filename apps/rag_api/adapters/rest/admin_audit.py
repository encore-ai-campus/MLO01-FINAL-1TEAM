"""감사 로그 조회 REST 서브 라우터(`/admin/v1/audit-logs`, `/admin/v1/audit-logs/export`, 2경로)."""
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import Response
from fastapi.routing import APIRoute

from rag_api.adapters.rest.deps import (_DOC_ADMIN_ONLY_403, _PRIVATE_NO_STORE, _PRIVATE_NO_STORE_HEADERS,
                                        require_feature)
from rag_api.audit import view
from rag_api.auth.context import AuthContext
from rag_api.contracts.audit_logs import AuditExportQuery, AuditLogListResponse, AuditLogQuery
from rag_api.contracts.common import ApiError, trace_id
from rag_api.shared.csv_export import CsvResponse
from rag_shared.audit import client_ip
from rag_shared.errors import error_responses, validation_message
from rag_shared.policy_settings import request_policy, request_reader


class FieldErrorRoute(APIRoute):
    """쿼리 검증 422 에 `error.field`(첫 오류의 쿼리 이름)를 더함(감사 조회 계획 v0.3 2절). 글은 공통 처리기와 같은 꼴."""

    def get_route_handler(self):
        handler = super().get_route_handler()

        async def route(request: Request) -> Response:
            try:
                return await handler(request)
            except RequestValidationError as exc:
                field = str(exc.errors()[0]["loc"][-1])
                raise ApiError(422, "VALIDATION_FAILED", validation_message(exc), {"field": field}) from None
        return route


router = APIRouter(route_class=FieldErrorRoute)
_ERRORS = error_responses({
    401: None, 403: _DOC_ADMIN_ONLY_403 + " 또는 문서 번호(doc_id) · 거부 까닭(reason)으로 찾을 권한 없음(error.field)",
    422: "VALIDATION_FAILED: 날짜 모양 · 기간 · PG 보관 분기 밖 · 모르는 액션 · 커서 · 행 수 초과(error.field)",
    500: None, 503: "SERVICE_UNAVAILABLE: DB 장애 또는 조회 감사(audit_log_view)를 남기지 못함"})


async def require_audit_admin(request: Request, ctx: Annotated[AuthContext, Depends(require_feature("view_audit"))]) -> view.Viewer:
    return view.Viewer(ctx.user_id, trace_id(request), client_ip(request),
                       request_policy(request, "request_limits").audit_range_max_days, view.reads_details(request_reader(request, ctx)))


AuditAdmin = Annotated[view.Viewer, Depends(require_audit_admin)]


@router.get("/audit-logs", summary="감사 로그 조회",
            responses={200: {"headers": _PRIVATE_NO_STORE_HEADERS}, **_ERRORS})
async def get_audit_logs(request: Request, response: Response, query: Annotated[AuditLogQuery, Query()],
                         viewer: AuditAdmin) -> AuditLogListResponse:
    result = await view.list_logs(request.app.state.pool, query, viewer)
    response.headers["Cache-Control"] = _PRIVATE_NO_STORE
    return result


@router.get("/audit-logs/export", summary="감사 로그 CSV 내려받기", response_class=Response, responses={
    200: {"description": "UTF-8 BOM CSV. 열: created_at, action, actor_user_id, actor_name, actor_dept, target_user_id, "
                         "ip_address, detail(JSON 글)",
          "content": {"text/csv": {"schema": {"type": "string"}}},
          "headers": {"Content-Disposition": {"description": 'attachment; filename="audit_<from>_<to>.csv"',
                                              "schema": {"type": "string"}},
                      **_PRIVATE_NO_STORE_HEADERS}},
    **_ERRORS})
async def export_audit_logs(request: Request, query: Annotated[AuditExportQuery, Query()],
                            viewer: AuditAdmin) -> CsvResponse:
    max_rows = request_policy(request, "request_limits").audit_export_max_rows
    result = await view.export_logs(request.app.state.pool, query, viewer, max_rows)
    result.headers["Cache-Control"] = _PRIVATE_NO_STORE
    return result
