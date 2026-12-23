"""Read-only WEB adapter for the proposed MLO01FINAL-185 review task projection."""
from datetime import date
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, Field, StrictStr, ValidationError

from ui.api_client import ApiFailure, call, invalid_response
from ui.doc_ids import valid_doc_id

Text = Annotated[StrictStr, Field(min_length=1)]
STATUS = {"pending": "검수 대기", "approved": "승인", "rejected": "반려", "revoked": "철회"}
QUEUE = "/admin/v1/review-tasks"


class ImpactTask(BaseModel):
    task_id: UUID
    task_type: Literal["law_impact"]
    status: Literal["pending", "approved", "rejected", "revoked"]
    target_id: Text
    title: Text
    version_id: UUID
    doc_version: Text
    law_id: Text
    law_version: Text


class Queue(BaseModel):
    tasks: list[ImpactTask]


class LawEdition(BaseModel):
    law_id: Text
    title: Text
    version: Text
    effective_from: date
    clause: Text
    text: Text


class Comparison(ImpactTask):
    policy_clause: Text
    policy_text: Text
    previous_law: LawEdition
    law: LawEdition


def changed():
    return ApiFailure(409, "REVIEW_CHANGED", "검수 상태 또는 판본이 변경되었습니다. 목록을 새로고침해 주세요.")


async def load_comparison(request, task):
    raw = await call(request, "GET", f"{QUEUE}/{task.task_id}", deadline=10)
    detail = Comparison.model_validate(raw)
    if (ImpactTask.model_validate(raw) != task or detail.law.law_id != task.law_id
            or detail.law.version != task.law_version or detail.previous_law.law_id != task.law_id
            or detail.previous_law.version == task.law_version
            or detail.previous_law.effective_from > detail.law.effective_from):
        raise changed()
    doc = await call(request, "GET", f"/admin/v1/documents/{task.target_id}", deadline=10)
    current = doc.get("current")
    if (doc.get("doc_id") != task.target_id or doc.get("doc_type") != "official_policy"
            or not isinstance(current, dict) or current.get("version_id") != str(task.version_id)
            or current.get("doc_version") != task.doc_version):
        raise changed()
    return detail


async def impact_context(request, selected, query):
    context = {"docs_view": "law_impact", "docs_query": query, "tasks": [], "statuses": STATUS}
    try:
        params = {"task_type": "law_impact"}
        if query:
            params["q"] = query
        raw = await call(request, "GET", QUEUE, params=params, deadline=10)
        tasks = Queue.model_validate(raw).tasks
        by_id = {str(task.task_id): task for task in tasks}
        if len(by_id) != len(tasks) or any(not valid_doc_id(t.target_id) for t in tasks):
            raise invalid_response()
        context["tasks"] = tasks
        task = by_id.get(selected) if selected else next(iter(tasks), None)
        if selected and not task:
            raise changed()
        if task:
            context["selected_id"] = str(task.task_id)
            context["comparison"] = await load_comparison(request, task)
    except ValidationError:
        raise invalid_response() from None
    except ApiFailure as exc:
        if exc.http_status == 401:
            raise
        if exc.http_status == 403:
            raise ApiFailure(403, "FORBIDDEN", "법령 영향 검수 내용을 열람할 권한이 없습니다.") from None
        if exc.http_status == 409:
            context["impact_error"] = changed().message
        else:
            context["impact_error"] = "법령 영향 검수 내용을 불러오지 못했습니다. 잠시 후 다시 시도해 주세요."
        context["http_status"] = exc.http_status
    return context
