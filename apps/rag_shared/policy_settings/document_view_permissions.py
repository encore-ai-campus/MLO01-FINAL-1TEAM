"""문서 보기의 규칙: 누가 · 어느 부서에 열린 문서를 · 어떤 종류까지. 판정은 `policy.document_view`.

- 하나라도 맞으면 볼 수 있고, 맞는 줄이 없으면 공개 문서만 본다. 공개 문서(D급)는 규칙과 상관없이 늘 보여 적지 않는다.
- A급은 이 설정으로 열리지 않는다. 열람 부서에 닿아도 A급의 문을 따로 지나야 한다.
- 두 칸을 모두 적어야 한다: 보기를 좁히면서 신고의 답변을 가릴 등급을 잊지 않게.
"""
from typing import Annotated, Literal

from pydantic import AfterValidator

from rag_shared.policy.who import DeptCode, DocType, PolicyModel, Who, listed, some_rules
from rag_shared.source_check import DOC_TYPES

VIEW_WORDS = ("ALL_EMP", "own_dept", "extra_depts")  # 전 직원 문서 · 내 주 부서 · 내 겸직 부서. 부서 코드가 아님
ViewDept = Literal["ALL_EMP", "own_dept", "extra_depts"] | DeptCode


def _view_depts(depts: tuple[str, ...]) -> tuple[str, ...]:
    if wrong := {"*", "PUBLIC"} & set(depts):
        raise ValueError(f"'{min(wrong)}' is not accepted here: use 'all' for every department, and public documents need no rule")
    return depts


def _levels(levels: tuple[str, ...]) -> tuple[str, ...]:
    return listed(levels) if levels else levels


class ViewRule(PolicyModel):
    who: Who
    allowed_depts: Literal["all"] | Annotated[tuple[ViewDept, ...], AfterValidator(listed), AfterValidator(_view_depts)]  # 문서의 열람 부서와 견줌
    doc_types: Annotated[tuple[DocType, ...], AfterValidator(listed)] = DOC_TYPES


class DocumentViewPermissions(PolicyModel):
    rules: Annotated[tuple[ViewRule, ...], AfterValidator(some_rules)]
    hide_answers_citing_levels: Annotated[tuple[Literal["B", "C"], ...], AfterValidator(_levels)]  # 신고를 보는 사람이 못 보는 인용이 이 등급이면 답변도 가림. A급은 늘 가림


# 회사가 안 바꿨을 때(서비스 기획서 v2.0 46 ~ 49줄, 14차 37줄, 25차 36 ~ 40줄): 시스템 관리자는 모든 부서, 나머지는 전 직원 문서와 자기 부서. 답변은 A급만 가림(22차 37줄)
DEFAULT_DOCUMENT_VIEW_PERMISSIONS = DocumentViewPermissions.model_validate({
    "rules": [
        {"who": {"roles": ["ADMIN"]}, "allowed_depts": "all"},
        {"who": {"roles": ["DEPT_MANAGER", "EMPLOYEE", "NEW_HIRE"]}, "allowed_depts": list(VIEW_WORDS)},
    ],
    "hide_answers_citing_levels": [],
})
