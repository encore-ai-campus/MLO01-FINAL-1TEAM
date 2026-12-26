"""`system_setting('anomaly_rules')` — 이상한 일을 찾는 규칙마다 켤지, 얼마 동안 몇 번이면 알릴지, 찾은 기록을 며칠 둘지.

규칙을 돌리는 것은 스트리밍이고 여기에는 값만 있다. `keep_days` 는 새벽 정리의 DB 함수가 읽는다. 규칙의 이름은 찾은 기록의 `rule_name` 과 같다.
모든 칸이 필수(기본을 채우지 않음). DB CHECK(증분 20261227_09)와 판정이 같다(통합 시험이 견준다).
"""
from typing import Annotated

from pydantic import AfterValidator, Field, StrictBool, StrictInt

from rag_shared.policy.who import PolicyModel, SecurityLevel, listed
from rag_shared.source_check import DEPT_LEVELS

Seconds = Annotated[StrictInt, Field(ge=1, le=86400)]


def _levels(levels: tuple[str, ...]) -> tuple[str, ...]:
    return listed(levels) if levels else levels


Levels = Annotated[tuple[SecurityLevel, ...], AfterValidator(_levels)]


class Rule(PolicyModel):
    enabled: StrictBool


class IntakeSeconds(PolicyModel):
    markdown: Seconds
    converted: Seconds  # Markdown 이 아닌 파일
    batch: Seconds  # 한꺼번에 들어온 것


class IngestionStuck(Rule):
    seconds: IntakeSeconds


class RestoreStuck(Rule):
    seconds: Seconds


class Burst(Rule):
    """`minutes` 분 안에 `count` 번."""
    minutes: Annotated[StrictInt, Field(ge=1, le=10080)]
    count: Annotated[StrictInt, Field(ge=1, le=100000)]


class MassAnswerView(Burst):
    levels: Levels


class MassDocumentView(MassAnswerView):
    other_depts: StrictBool  # 등급과 상관없이 다른 부서의 문서도 셈


class AnomalyRules(PolicyModel):
    keep_days: Annotated[StrictInt, Field(ge=7, le=365)]
    ingestion_stuck: IngestionStuck
    restore_stuck: RestoreStuck
    grade_a_probe: Burst
    mass_document_view: MassDocumentView
    mass_answer_view: MassAnswerView
    feedback_spike: Burst


# 회사가 안 바꿨을 때. 로그 · 이벤트 파이프라인 설계 v0.4 510 ~ 515줄, 보관은 25차 76줄. 원문에 없는 값: `converted`(5분에 변환 상한 60초를 더함), `mass_answer_view`(문서 열람과 같은 값), `feedback_spike.count`
DEFAULT_ANOMALY_RULES = AnomalyRules.model_validate({
    "keep_days": 90,
    "ingestion_stuck": {"enabled": True, "seconds": {"markdown": 300, "converted": 360, "batch": 1800}},
    "restore_stuck": {"enabled": True, "seconds": 300},
    "grade_a_probe": {"enabled": True, "minutes": 5, "count": 5},
    "mass_document_view": {"enabled": True, "minutes": 10, "count": 30, "levels": DEPT_LEVELS, "other_depts": True},
    "mass_answer_view": {"enabled": True, "minutes": 10, "count": 30, "levels": DEPT_LEVELS},
    "feedback_spike": {"enabled": True, "minutes": 1440, "count": 10},
})
