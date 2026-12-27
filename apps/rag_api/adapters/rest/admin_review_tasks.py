"""할 일 목록 REST 서브 라우터(`GET /admin/v1/review-tasks`, 1.0 밖)."""
from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response

from rag_api.adapters.rest.deps import _FEATURE_403, _PRIVATE_NO_STORE, _PRIVATE_NO_STORE_HEADERS, _check_dept, doc_access, request_features, require_trusted_active
from rag_api.auth.context import AuthContext
from rag_api.contracts.common import ApiError
from rag_api.inbox import Inbox, ReviewTaskList, list_tasks
from rag_api.knowledge.routes import keeper_of
from rag_shared.errors import error_responses
from rag_shared.policy.permission import Granted
from rag_shared.policy_settings import request_policy

router = APIRouter()


async def require_inbox(request: Request, ctx: Annotated[AuthContext, Depends(require_trusted_active)]) -> Inbox:
    """할 일이 하나라도 올 수 있는 사람. 부서로 나누는 일을 맡았는데 주 부서를 모르면 503(빠진 목록을 내지 않음)."""
    who, mine = doc_access(request, ctx), request_features(request, ctx)
    documents = Granted(who.reader, (*who.manage.rules, *who.review.rules))  # `require_doc_reader` 와 같이 합쳐서 봄
    jobs = [documents, *(mine.granted_for(feature) for feature in ("edit_dictionary", "review_feedback", "review_knowledge"))]
    if not any(job.rules for job in jobs):
        raise ApiError(403, "ROLE_REQUIRED", "이 기능의 권한이 필요합니다.")
    for job in jobs:
        _check_dept(job)
    return Inbox(who, mine, request_policy(request, "feedback_policy"), keeper_of(request, ctx, "review_knowledge"), request_policy(request, "search_tuning").display.snippet_chars)


@router.get("/review-tasks", summary="할 일 목록",
            responses={
                200: {"headers": _PRIVATE_NO_STORE_HEADERS},
                **error_responses({401: None, 403: _FEATURE_403, 500: None, 503: None}),
            })
async def get_review_tasks(request: Request, response: Response, inbox: Annotated[Inbox, Depends(require_inbox)]) -> ReviewTaskList:
    """검수를 기다리는 문서, 점검 기한이 지난 문서, 사전 후보, 답변 신고, 규정 충돌의 후보와 다시 확인 가운데 내가 처리할 수 있는 것. 처리는 종류마다의 API 로 합니다."""
    response.headers["Cache-Control"] = _PRIVATE_NO_STORE
    return await list_tasks(request.app.state.pool, inbox)
