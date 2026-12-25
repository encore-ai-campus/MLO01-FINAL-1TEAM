"""글로 바꾼 판을 Markdown 으로 받는 REST 경로. 검수자뿐 아니라 올린 직원도 불러 문서 관리 라우터와 의존성이 다름."""
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response

from rag_api.adapters.rest.deps import (
    DocIdPath,
    _DOC_REVIEW_403,
    _PRIVATE_NO_STORE,
    _PRIVATE_NO_STORE_HEADERS,
    require_trusted_active,
    workflow_policy,
)
from rag_api.auth.context import AuthContext
from rag_api.contracts.common import trace_id
from rag_api.documents import admin as documents_admin
from rag_shared import rate_limits
from rag_shared.audit import client_ip
from rag_shared.errors import error_responses

router = APIRouter()


@router.get("/documents/{doc_id}/versions/{version_id}/markdown", summary="바꾼 글 받기", response_class=Response, responses={
    200: {"description": "글로 바꾼 판(검수 대기 · 반려)을 다시 올릴 수 있는 Markdown 으로. 개인정보를 가린 글이고, 머리말은 서버가 다시 씀",
          "content": {"text/markdown": {"schema": {"type": "string"}}},
          "headers": {"Content-Disposition": {"description": 'attachment; filename="<doc_id>_<doc_version>.md"',
                                              "schema": {"type": "string"}},
                      **_PRIVATE_NO_STORE_HEADERS}},
    **error_responses({
        401: None, 403: _DOC_REVIEW_403,
        404: "NOT_FOUND: 없는 문서·판, 올린 사람도 검수자도 아님, 지금 열람할 수 없는 문서, 소속 밖 A급(관리자도), Markdown 으로 올린 판, "
             "퇴사자 폐기로 글을 지운 판",
        409: "REVIEW_VERSION_CHANGED: 대상 판이 검수 대기 · 반려가 아님",
        422: None, 429: None, 500: None, 503: None})})
async def admin_get_version_markdown(request: Request, doc_id: DocIdPath, version_id: UUID,
                                     ctx: Annotated[AuthContext, Depends(require_trusted_active)]) -> Response:
    """그 판을 올린 사람과 검수할 수 있는 사람. 원문 보기와 같은 호출 한도."""
    tid = trace_id(request)
    await rate_limits.enforce(request, ctx, "document", tid)
    name, text = await documents_admin.get_version_markdown(request.app.state.pool, doc_id, version_id, ctx, tid,
                                                            ip=client_ip(request), policy=workflow_policy(request))
    return Response(text, media_type="text/markdown", headers={
        "Cache-Control": _PRIVATE_NO_STORE, "Content-Disposition": f'attachment; filename="{name}"'})
