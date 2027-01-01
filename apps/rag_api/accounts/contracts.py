"""계정 찾기와 바꾸기의 요청과 응답. 메일과 로그인 ID 는 내지 않음."""
from datetime import date
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from rag_api.contracts.common import PgText
from rag_api.contracts.documents_admin import DeptCode, OptionalReason, StrictDate
from rag_shared.auth_context import RoleKey
from rag_shared.policy_settings.account_permissions import AccountAction
from rag_shared.policy_settings.offboarding_purge import Cause
from rag_shared.source_check import DEPT_CODE_MAX

NAME_MAX, PAGE_MAX = 64, 100  # 계정 이름의 열 폭, 한 쪽의 상한
AccountStatus = Literal["ACTIVE", "INACTIVE"]


class AccountQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: AccountStatus = Field(default="ACTIVE", description="승인된 계정 또는 꺼진 계정. 꺼진 계정은 할 수 있는 일이 남은 사람에게만 나옴(되살리기 · 까닭 고치기, 거둘 한시 열람이나 뺄 겸직이 있을 때)")
    q: Annotated[PgText, Field(min_length=1, max_length=NAME_MAX, description="이름의 일부")] | None = None
    dept_code: Annotated[PgText, Field(min_length=1, max_length=DEPT_CODE_MAX, description="주 부서")] | None = None
    role: RoleKey | None = None
    cursor: UUID | None = Field(default=None, description="앞 응답의 next_cursor")
    limit: Annotated[int, Field(ge=1, le=PAGE_MAX)] = 20


class DeptGrant(BaseModel):
    grant_id: UUID
    dept_code: str
    valid_from: date
    valid_until: date = Field(description="열려 있는 마지막 날(한국 날짜, 그날 23:59:59 까지)")


class AccountItem(BaseModel):
    user_id: UUID
    name: str
    dept_code: str | None
    extra_depts: list[str]
    dept_grants: list[DeptGrant] = Field(description="정한 날까지 B급을 열어 준 다른 부서. 거두지 않았고 끝나지 않은 것만(아직 시작하지 않은 것도)")
    role: str
    role_name: str = Field(description="설정 `roles` 의 이름")
    status: AccountStatus
    access_end_date: date | None = Field(description="이용할 수 있는 마지막 날(한국 날짜, 그날 23:59:59 까지). null 이면 기한 없음")
    can: list[AccountAction] = Field(description="요청자가 이 계정에 할 수 있는 일. 자기 계정이면 비어 있음. 꺼진 계정의 grant_dept 와 set_extra_depts 는 거두기와 빼기만, deactivate 는 까닭 고치기")
    extra_a_blocked: bool = Field(description="겸직 부서가 있어, 그 부서의 A급이 새로 열리거나 더 오래 열리는 바꾸기(되살리기 · 역할 올리기 · 종료일 늦추기)가 이 요청자에게는 막히는 계정인지. "
                                              "겸직을 먼저 빼거나 `open_extra_a` 가 있는 사람이 함")
    personal_data_removal_on: date | None = Field(
        description="이 사람의 이메일 · 사번을 문서에서 지우는 가장 빠른 날. 지우면 되돌릴 수 없음. 켜진 계정은 종료일로, 꺼진 계정은 꺼진 때(사람이 짚었으면 짚은 때)로 셈함. "
                    "지난 날이면 이미 지웠거나 다음 밤에 지움. null 이면 지우지 않음. 지운 뒤에 회사가 폐기 설정을 바꾸면 새 설정으로 셈한 날이 나오므로, 이 칸으로는 이미 지웠는지 알 수 없음. 지운 뒤에 까닭을 휴직 등으로 고쳐도 null 이 됨")


class AssignableRole(BaseModel):
    role: str
    name: str


class DeactivateCause(BaseModel):
    cause: Cause
    personal_data_removal_on: date | None = Field(description="지금 이 까닭으로 끄면 그 사람의 이메일 · 사번을 문서에서 지우는 날. 되돌릴 수 없으므로 끄기 전에 보임. null 이면 지우지 않음")


class AccountListResponse(BaseModel):
    total: int = Field(description="거름에 맞는 사람 수")
    assignable_roles: list[AssignableRole] = Field(description="요청자가 줄 수 있는 역할")
    deactivate_causes: list[DeactivateCause] = Field(description="바로 끌 때 고를 수 있는 까닭. 끌 수 있는 사람이 없으면 비어 있음")
    accounts: list[AccountItem]
    next_cursor: UUID | None


class RoleChangeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: RoleKey
    reason: OptionalReason = None


class EndDateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    access_end_date: StrictDate | None = Field(description="이용할 수 있는 마지막 날. 지난 날도 받고, 어제나 그 앞이면 바로 막힘. null 이면 기한 없음")
    reason: OptionalReason = None


class DeptGrantRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    dept_code: DeptCode
    valid_from: StrictDate | None = Field(default=None, description="여는 첫날. 오늘(한국)이나 그 뒤. 없으면 오늘")
    valid_until: StrictDate = Field(description="열려 있는 마지막 날. 첫날부터 설정 `dept_grants` 의 `max_days` 일까지")
    reason: OptionalReason = None


class ExtraDeptsRequest(BaseModel):
    """목록을 통째로 받지 않음: 다른 사람이 방금 뺀 부서를 낡은 화면이 되살리지 않게."""
    model_config = ConfigDict(extra="forbid")
    add: list[DeptCode] = Field(default=[], max_length=PAGE_MAX, description="더할 부서. 이미 있는 것은 그대로")
    remove: list[DeptCode] = Field(default=[], max_length=PAGE_MAX, description="뺄 부서. 없는 것은 그대로")
    reason: OptionalReason = None


class DeactivateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    cause: Cause = Field(description="security: 계정이 샜거나 의심됨 · on_leave: 휴직 · resigned: 퇴사. 어느 것을 퇴사로 보고 문서의 이메일 · 사번을 지울지는 설정 `offboarding_purge` 의 `reasons`")
    reason: OptionalReason = Field(default=None, description="적은 글. 감사의 `note` 에 남음")


class ReactivateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    access_end_date: StrictDate | None = Field(description="되살린 뒤의 마지막 날. 오늘(한국)이나 그 뒤, 또는 기한 없음(null)")
    reason: OptionalReason = None
