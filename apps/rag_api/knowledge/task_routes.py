"""제 화면이 없는 할 일을 보고 답하기(`/admin/v1/review-tasks/{task_id}`, 일 `review_knowledge`)의 REST 서브 라우터."""
from uuid import UUID

from fastapi import APIRouter, Depends, Request

from rag_api.adapters.rest.admin_ontology import _no_store
from rag_api.adapters.rest.deps import _FEATURE_403, doc_access, review_cycle
from rag_api.knowledge import answers
from rag_api.knowledge.routes import PairKeeper, _reads, _writes
from rag_api.knowledge.task_contracts import ReviewTaskResponse, TaskDecisionRequest, TaskDecisionResponse
from rag_shared.errors import error_responses

router = APIRouter(dependencies=[Depends(_no_store)])
TASK = "/review-tasks/{task_id}"
_TASK_404 = "NOT_FOUND: 없는 할 일(볼 수 없거나 A급인 문서의 할 일, 맡지 않은 할 일 포함)"
_OTHER = "CONFLICT: 다른 화면에서 답하는 할 일(OTHER_SCREEN)"


@router.get(TASK, summary="할 일 하나: 부서에 추천한 문서 · 바뀐 법을 가리키는 사규", responses=_reads() | error_responses({404: _TASK_404, 409: _OTHER}))
async def admin_get_review_task(task_id: UUID, keeper: PairKeeper) -> ReviewTaskResponse:
    return await answers.get_task(keeper, task_id)


@router.post(TASK + "/decision", summary="할 일에 답하기", responses=_writes(
    _OTHER + " · 이미 답함(TASK_DECIDED) · 끈 부서(DEPT_INACTIVE)", _TASK_404, forbidden=_FEATURE_403 + " · 문서의 열람 부서를 바꿀 권한이 없는 사람이 추천을 승인함"))
async def admin_decide_review_task(request: Request, task_id: UUID, body: TaskDecisionRequest, keeper: PairKeeper) -> TaskDecisionResponse:
    return await answers.decide_task(keeper, task_id, body, answers.Editor(doc_access(request, keeper.ctx), review_cycle(request)))
