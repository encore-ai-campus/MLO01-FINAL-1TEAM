"""문서를 보여 주는 서비스(검색 · 원문 보기)가 쓰는 회사 설정 묶음."""
from collections.abc import Mapping
from dataclasses import dataclass

from fastapi import Request

from rag_api.knowledge_engine.conflict_priority import Policy as ConflictPolicy
from rag_api.settings.snapshot import request_departments
from rag_shared.policy_settings import request_policy
from rag_shared.policy_settings.answer_evidence import AnswerEvidence
from rag_shared.policy_settings.answer_texts import AnswerTexts
from rag_shared.policy_settings.document_conflicts import DEFAULT_DOCUMENT_CONFLICTS, DocumentConflicts
from rag_shared.policy_settings.document_review_cycle import DocumentReviewCycle
from rag_shared.policy_settings.search_tuning import SearchTuning


@dataclass(frozen=True)
class DisplaySettings:
    """요청 하나가 쓰는 값: 요청에 고정한 스냅샷에서 읽음."""
    departments: Mapping[str, str]  # 부서 코드 → 표시 이름
    review_cycle: DocumentReviewCycle  # `unverified` 배지
    evidence: AnswerEvidence  # 관련 법령의 유사도 하한
    texts: AnswerTexts  # 협조 안내, 규정 충돌의 안내
    tuning: SearchTuning
    conflicts: DocumentConflicts = DEFAULT_DOCUMENT_CONFLICTS  # 충돌 쌍의 기본 우선순위

    @property
    def conflict_policy(self) -> ConflictPolicy:
        return ConflictPolicy(self.conflicts.priority, self.texts, self.departments)


def request_display(request: Request) -> DisplaySettings:
    return DisplaySettings(request_departments(request), request_policy(request, "document_review_cycle"),
                           request_policy(request, "answer_evidence"), request_policy(request, "answer_texts"),
                           request_policy(request, "search_tuning"), request_policy(request, "document_conflicts"))
