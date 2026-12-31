"""역할 바꾸기의 요청과 응답. 메일과 로그인 ID 는 내지 않음."""
from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from rag_api.contracts.common import PgText
from rag_api.contracts.documents_admin import OptionalReason
from rag_shared.auth_context import RoleKey
from rag_shared.source_check import DEPT_CODE_MAX

NAME_MAX, PAGE_MAX = 64, 100  # 계정 이름의 열 폭, 한 쪽의 상한


class AccountQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    q: Annotated[PgText, Field(min_length=1, max_length=NAME_MAX, description="이름의 일부")] | None = None
    dept_code: Annotated[PgText, Field(min_length=1, max_length=DEPT_CODE_MAX, description="주 부서")] | None = None
    role: RoleKey | None = None
    cursor: UUID | None = Field(default=None, description="앞 응답의 next_cursor")
    limit: Annotated[int, Field(ge=1, le=PAGE_MAX)] = 20


class AccountItem(BaseModel):
    user_id: UUID
    name: str
    dept_code: str | None
    extra_depts: list[str]
    role: str
    role_name: str = Field(description="설정 `roles` 의 이름")


class AssignableRole(BaseModel):
    role: str
    name: str


class AccountListResponse(BaseModel):
    total: int = Field(description="거름에 맞는 사람 수")
    assignable_roles: list[AssignableRole] = Field(description="요청자가 줄 수 있는 역할")
    accounts: list[AccountItem]
    next_cursor: UUID | None


class RoleChangeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: RoleKey
    reason: OptionalReason = None
