"""질의 확장에 쓰는 개념의 조건(경계 계약 2.7, 통합 적용 프롬프트 3단계 2번, 04 v2.1 4.3 1번).

검색·AI 답변에서 개념을 쓰는 곳(동의어 확장·대표 사규 후보·용어 카드·개념 칩·존재 공개 안내의 제목 매칭)은 모두 이 함수로 거릅니다.
"""
from collections.abc import Collection
from typing import Protocol

from rag_shared.policy.document_view import Viewer, can_view
from rag_shared.policy.protection import derivable


class ConceptAccess(Protocol):
    status: str
    is_active: bool
    security_level: str
    allowed_depts: Collection[str]


def usable_concept(c: ConceptAccess, v: Viewer) -> bool:
    """`status = 'approved' AND is_active AND security_level IN ('B','C','D')` 이고 문서와 같은 판정(`can_view`)을 지남.

    비로그인·승인 전은 D급 개념만 씁니다.
    """
    if not _is_open(c):
        return False
    return derivable(c.security_level) and can_view(v, {"security_level": c.security_level, "allowed_depts": c.allowed_depts, "doc_type": None})  # A급 파생 용어는 적재 금지(CHECK·트리거). 여기서도 한 번 더 막음


def _is_open(c: ConceptAccess) -> bool:
    return c.status == "approved" and c.is_active

