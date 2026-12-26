"""`system_setting('ontology_policy')` — 용어 추가 기본값 · 부서 관리자 변경 요청(정책 설정화 계획 1.1 C11 · 1.2)."""
from typing import Literal

from pydantic import StrictBool, model_validator

from rag_shared.policy.permission import PolicyModel, RoleName, _check_unique

TermType = Literal["policy", "form", "process", "jargon"]  # ontology_concept.term_type CHECK(계약 값)


class CreateDefaults(PolicyModel):
    term_type: TermType = "jargon"
    security_level: Literal["C", "D"] = "C"  # 기본값으로 B 는 부서 목록이 필요하고 A 는 사전에 넣지 않음


class ChangeRequests(PolicyModel):
    enabled: StrictBool = True
    roles: tuple[RoleName, ...] = ("DEPT_MANAGER",)

    @model_validator(mode="after")
    def check_roles(self):
        _check_unique(self.roles, "roles")
        return self


class OntologyPolicy(PolicyModel):
    create_defaults: CreateDefaults = CreateDefaults()
    change_requests: ChangeRequests = ChangeRequests()
