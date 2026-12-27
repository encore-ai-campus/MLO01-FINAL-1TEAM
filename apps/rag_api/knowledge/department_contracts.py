"""부서 관리(`/admin/v1/departments*`)의 요청과 응답."""
from typing import Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints

from rag_api.contracts.common import PgText
from rag_api.knowledge.contracts import Description, _Request
from rag_shared.concept_input import Pack

NAME_MAX, AD_GROUP_MAX, FOCUS_MAX = 64, 128, 30  # 앞의 둘은 열 폭
LINE = r"^[^\x00-\x1f\x7f]+$"  # 이름은 한 줄: 답변의 안내 글과 화면의 고르는 칸에 그대로 들어감
DeptName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=NAME_MAX, pattern=LINE)]
AdGroup = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=AD_GROUP_MAX, pattern=LINE)]
FocusConcepts = Annotated[list[PgText], Field(max_length=FOCUS_MAX)]


class DepartmentCreateRequest(_Request):
    dept_code: Annotated[str, Field(pattern=r"^[A-Z][A-Z0-9_]{0,31}$")]
    default_name: DeptName
    layer_group: Literal["common", "admin", "business", "tf"] = "tf"  # DB CHECK 와 같음
    ad_group_name: AdGroup | None = None
    mission_profile: Description | None = None
    focus_concept_ids: FocusConcepts = []


class DepartmentUpdateRequest(_Request):
    """보낸 칸만 바꿈. 코드는 못 바꿈: 문서 · 계정 · 규칙이 가리킴."""
    default_name: DeptName = None
    pack_labels: dict[Pack, DeptName] = Field(default=None, description="업무 팩마다 보일 이름. 보내면 통째로 바뀜")
    ad_group_name: AdGroup | None = None
    mission_profile: Description | None = None
    focus_concept_ids: FocusConcepts = None
    is_active: bool = None


class Department(BaseModel):
    dept_code: str
    dept_name: str = Field(description="지금 화면에 보이는 이름: 활성 팩의 이름표, 없으면 `default_name`")
    default_name: str
    pack_labels: dict[str, str]
    layer_group: str
    ad_group_name: str | None
    mission_profile: str | None
    focus_concept_ids: list[str] = Field(description="요청자가 볼 수 있는 용어만")
    is_active: bool
    people: int = Field(description="이 부서가 주 부서나 겸직 부서인 켜진 계정의 수")
    owned_documents: int = Field(description="소관이 이 부서인 게시 중인 문서의 수. 요청자가 볼 수 있는 것만. 꺼진 부서면 소관을 옮겨야 새 판을 올릴 수 있는 문서")


class DepartmentListResponse(BaseModel):
    departments: list[Department]
    trace_id: str


class DepartmentResponse(Department):
    warnings: list[str] = []
    trace_id: str
