"""`system_setting('feedback_policy')` — 신고 처리 전이 표 · 끝 상태 · 평가셋 내보내기 등급(정책 설정화 계획 1.1 C8 · C9)."""
from typing import Literal

from pydantic import model_validator

from rag_shared.policy.who import PolicyModel, check_unique

FeedbackState = Literal["open", "in_review", "resolved", "dismissed"]  # answer_feedback.review_status CHECK(계약 값)
HANDLED = ("resolved", "dismissed")  # 누군가 처리한 상태
START_STATE = "open"  # 신고는 늘 open 으로 들어옴(DB 기본값)


class FeedbackPolicy(PolicyModel):
    transitions: dict[FeedbackState, tuple[FeedbackState, ...]] = {
        "open": ("in_review", "resolved", "dismissed"),
        "in_review": ("resolved", "dismissed"),
    }
    final_states: tuple[FeedbackState, ...] = ("resolved", "dismissed")
    golden_export_levels: tuple[Literal["C", "D"], ...] = ("C", "D")  # A 제외는 ①, B 는 보안 회신 전이라 좁히기만

    def ended(self, status: str) -> bool:
        """더 갈 곳이 없는 상태도 끝난 것."""
        return status in self.final_states or not self.transitions.get(status)

    def unhandled(self, status: str) -> bool:
        """아직 아무도 끝내지 않은 신고. `ended` 의 반대가 아님: 회사가 다시 열 수 있게 한 처리 완료도 처리한 것."""
        return status not in HANDLED and not self.ended(status)

    @model_validator(mode="after")
    def check_table(self):
        check_unique(self.final_states, "final_states")
        check_unique(self.golden_export_levels, "golden_export_levels")
        if not self.golden_export_levels:
            raise ValueError("golden_export_levels must not be empty")
        if START_STATE not in self.transitions:
            raise ValueError("transitions must start from 'open'")
        if set(self.final_states) & set(self.transitions):
            raise ValueError("final_states must not have outgoing transitions")
        known = set(self.transitions) | set(self.final_states)
        for state, targets in self.transitions.items():
            check_unique(targets, f"transitions.{state}")
            if not set(targets) <= known:
                raise ValueError(f"transitions.{state} targets a state outside the table")
        return self
