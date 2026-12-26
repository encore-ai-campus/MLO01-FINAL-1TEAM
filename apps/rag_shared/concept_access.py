"""질의 확장에 쓰는 개념의 조건(경계 계약 2.7, 통합 적용 프롬프트 3단계 2번, 04 v2.1 4.3 1번).

검색·AI 답변에서 개념을 쓰는 곳(동의어 확장·대표 사규 후보·용어 카드·개념 칩·존재 공개 안내의 제목 매칭)은 모두 이 함수로 거릅니다.
"""
from collections.abc import Collection
from typing import Protocol

from rag_shared.policy.protection import derivable


class ConceptAccess(Protocol):
    status: str
    is_active: bool
    security_level: str
    allowed_depts: Collection[str]


def usable_concept(c: ConceptAccess, visible: Collection[str] | None) -> bool:
    """`status = 'approved' AND is_active AND security_level IN ('B','C','D') AND allowed_depts && visible`.

    `visible` 은 문서와 같은 열람 집합이고 None 은 전체(ADMIN)입니다. 비로그인·승인 전은 `{PUBLIC}` 이라 D급 개념만 씁니다.
    """
    if not _is_open(c):
        return False
    return derivable(c.security_level) and _is_visible_to(c, visible)  # A급 파생 용어는 적재 금지(CHECK·트리거). 여기서도 한 번 더 막음


def _is_open(c: ConceptAccess) -> bool:
    return c.status == "approved" and c.is_active


def _is_visible_to(c: ConceptAccess, visible: Collection[str] | None) -> bool:
    return visible is None or not set(c.allowed_depts).isdisjoint(visible)
