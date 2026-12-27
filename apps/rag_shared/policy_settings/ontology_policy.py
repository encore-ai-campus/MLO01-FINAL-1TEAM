"""`system_setting('ontology_policy')` — 용어 추가 기본값 · 부서 관리자 변경 요청(정책 설정화 계획 1.1 C11 · 1.2) · 새 부서에 추천할 문서 수."""
from typing import Annotated, Literal

from pydantic import Field, StrictBool, StrictInt, model_validator

from rag_shared.policy.who import PolicyModel, RoleName, check_unique

TermType = Literal["policy", "form", "process", "jargon"]  # ontology_concept.term_type CHECK(계약 값)


class CreateDefaults(PolicyModel):
    term_type: TermType = "jargon"
    security_level: Literal["C", "D"] = "C"  # 기본값으로 B 는 부서 목록이 필요하고 A 는 사전에 넣지 않음


class ChangeRequests(PolicyModel):
    enabled: StrictBool = True
    roles: tuple[RoleName, ...] = ("DEPT_MANAGER",)

    @model_validator(mode="after")
    def check_roles(self):
        check_unique(self.roles, "roles")
        return self


class OntologyPolicy(PolicyModel):
    create_defaults: CreateDefaults = CreateDefaults()
    change_requests: ChangeRequests = ChangeRequests()
    recommend_documents_max: Annotated[StrictInt, Field(ge=0, le=200)] = 20  # 부서의 목적에 맞는 문서를 많아야 이만큼 추천. 0 이면 안 함. 원문 없음
