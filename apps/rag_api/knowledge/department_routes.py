"""부서 관리(`/admin/v1/departments`, 일 `manage_departments`)의 REST 서브 라우터."""
from typing import Annotated

from fastapi import APIRouter, Depends, Request

from rag_api.adapters.rest.admin_ontology import _no_store
from rag_api.contracts.common import PgText
from rag_api.knowledge import departments
from rag_api.knowledge.access import Keeper
from rag_api.knowledge.department_contracts import (DepartmentCreateRequest, DepartmentListResponse, DepartmentResponse, DepartmentUpdateRequest)
from rag_api.knowledge.departments import DeptSettings
from rag_api.knowledge.routes import _reads, _writes, keeper_for
from rag_shared.auth_context import pin_settings_snapshot
from rag_shared.policy_settings import request_policy

router = APIRouter(dependencies=[Depends(_no_store)])
DEPARTMENTS = "/departments"


def dept_settings(request: Request) -> DeptSettings:
    return DeptSettings(pin_settings_snapshot(request).active_pack, request_policy(request, "ontology_policy").recommend_documents_max, request_policy(request, "auto_classify").hold_dept)


DeptKeeper = Annotated[Keeper, Depends(keeper_for("manage_departments"))]
Settings = Annotated[DeptSettings, Depends(dept_settings)]


@router.get(DEPARTMENTS, summary="부서 목록(끈 부서 포함)", responses=_reads())
async def admin_list_departments(keeper: DeptKeeper, settings: Settings) -> DepartmentListResponse:
    return await departments.list_departments(keeper, settings)


@router.post(DEPARTMENTS, summary="부서 · 임시 조직 만들기", status_code=201, responses=_writes("CONFLICT: 이미 있는 부서 코드(DEPT_EXISTS)", None, ok=201))
async def admin_create_department(body: DepartmentCreateRequest, keeper: DeptKeeper, settings: Settings) -> DepartmentResponse:
    return await departments.create_department(keeper, body, settings)


@router.patch(DEPARTMENTS + "/{dept_code}", summary="부서 고치기 · 끄기", responses=_writes("CONFLICT: 전사 공통은 끌 수 없음(COMMON_DEPT) · 보류한 문서를 두는 부서는 끌 수 없음(HOLD_DEPT)", "NOT_FOUND: 없는 부서"))
async def admin_update_department(dept_code: PgText, body: DepartmentUpdateRequest, keeper: DeptKeeper, settings: Settings) -> DepartmentResponse:
    return await departments.update_department(keeper, dept_code, body, settings)
