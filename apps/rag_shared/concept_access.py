"""질의 확장에 쓰는 개념의 조건(경계 계약 2.7, 통합 적용 프롬프트 3단계 2번, 04 v2.1 4.3 1번).

검색·AI 답변에서 개념을 쓰는 곳(동의어 확장·대표 사규 후보·용어 카드·개념 칩·존재 공개 안내의 제목 매칭)은 모두 이 함수로 거릅니다.
"""
from collections.abc import Collection
from typing import Protocol

from rag_shared.policy.document_view import Viewer, can_view, view_sql
from rag_shared.policy.protection import derivable
from rag_shared.sql import Sql


class ConceptAccess(Protocol):
    status: str
    is_active: bool
    security_level: str
    allowed_depts: Collection[str]
    source_doc_type: str | None


def concept_in_view(v: Viewer, level: str, allowed_depts: Collection[str], source_doc_type: str | None) -> bool:
    """용어의 열람 값이 이 사람의 범위에 드는지: 출처 문서가 있으면 그 문서의 종류로, 없으면 부서만 봄. 켜져 있는지는 안 봄."""
    return can_view(v if source_doc_type else v.any_type(), {"security_level": level, "allowed_depts": allowed_depts, "doc_type": source_doc_type})


def _expr(value: str | Sql) -> Sql:
    return value if isinstance(value, Sql) else Sql(value)


def concept_view_sql(v: Viewer, level: str | Sql, allowed_depts: str | Sql, doc_type: str | Sql | None = None) -> Sql:
    """`concept_in_view` 와 같은 SQL 조건. `doc_type` 이 없으면 부서 · 등급만(`v.any_type()`)."""
    if v.everything:
        return Sql("TRUE")
    no_type = view_sql(v.any_type(), "_cv")
    head = (Sql("EXISTS (SELECT 1 FROM (SELECT (") + _expr(level) + Sql(")::text AS security_level, (")
            + _expr(allowed_depts) + Sql(")::text[] AS allowed_depts"))
    if doc_type is None:
        return head + Sql(") AS _cv WHERE ") + no_type + Sql(")")
    return (head + Sql(", (") + _expr(doc_type) + Sql(")::text AS doc_type) AS _cv WHERE CASE WHEN _cv.doc_type IS NOT NULL THEN ")
            + view_sql(v, "_cv") + Sql(" ELSE ") + no_type + Sql(" END)"))


def usable_concept(c: ConceptAccess, v: Viewer) -> bool:
    """`status = 'approved' AND is_active AND security_level IN ('B','C','D')` 이고 문서와 같은 판정(`concept_in_view`)을 지남.

    비로그인·승인 전은 D급 개념만 씁니다.
    """
    if not _is_open(c):
        return False
    return derivable(c.security_level) and concept_in_view(v, c.security_level, c.allowed_depts, c.source_doc_type)  # A급 파생 용어는 적재 금지(CHECK·트리거). 여기서도 한 번 더 막음


def _is_open(c: ConceptAccess) -> bool:
    return c.status == "approved" and c.is_active

