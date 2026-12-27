"""`system_setting('dept_grants')` — 다른 부서를 정한 날까지 열어 주는 한시 열람(`user_dept_grant`)의 한계. 저장한 뒤에 새로 여는 것부터 듣는다.

끝날은 꼭 있어야 하지만(23차 120줄) 먼 날을 적으면 늘 열린 것과 같아져 상한을 둔다: "영구 권한 누적 차단"(25차 40줄). 366 은 원문이 없다.
DB CHECK(증분 20261231_04)와 판정이 같고 통합 시험이 견준다.
"""
from typing import Annotated

from pydantic import Field, StrictInt

from rag_shared.policy.who import PolicyModel


class DeptGrantsPolicy(PolicyModel):
    max_days: Annotated[StrictInt, Field(ge=1, le=3660)]  # 시작하는 날과 끝나는 날을 모두 셈. 1 이면 그날 하루


DEFAULT_DEPT_GRANTS = DeptGrantsPolicy(max_days=366)
