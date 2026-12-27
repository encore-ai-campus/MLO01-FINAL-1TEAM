"""`system_setting('retention_policy')` — 지난 판 조각 · 감사 DB 분기 · 작업 결과를 남기는 기간.

DB 정리 함수(`fn_get_retention_setting`, 증분 20261223_01)와 PIPE 보관 · 이관이 같은 값을 쓴다. 범위 · 기본은 DB 함수와 같고
통합 시험이 대조한다. 네 칸 모두 필수(기본을 채우지 않음): DB 함수가 빠진 칸을 거부하고, 고칠 때 한 칸만 보내 나머지가
기본으로 돌아가 지우는 범위가 넓어지지 않게. 정수만(`1.0` · `true` · `"5"` 거부 — DB 함수도 거부하는 꼴).
"""
from typing import Annotated

from pydantic import Field, StrictInt

from rag_shared.policy.who import PolicyModel


class RetentionPolicy(PolicyModel):
    chunk_keep_versions: Annotated[StrictInt, Field(ge=1, le=50)]  # 현행 밖 최근 N판의 조각은 DB 에 남김
    chunk_keep_years: Annotated[StrictInt, Field(ge=1, le=10)]  # 최근 M년 안의 판 조각도 남김
    audit_db_keep_quarters: Annotated[StrictInt, Field(ge=2, le=20)]  # 감사 · 신고 · 문서 이력의 DB 분기 파티션(S3 3년 보관은 따로)
    job_result_keep_days: Annotated[StrictInt, Field(ge=7, le=365)]  # 작업 결과(진행 상태 조회)


DEFAULT_RETENTION_POLICY = RetentionPolicy(chunk_keep_versions=5, chunk_keep_years=3, audit_db_keep_quarters=4,
                                           job_result_keep_days=90)
