"""ⓐ2(누구에게도 쓰지 않음, `protection.derivable`)의 조건을 SQL 조각으로 옮겨 적음. 사람마다 다른 열람 조건은 `document_view.view_sql`."""
from rag_shared.policy.protection import GRADE_A
from rag_shared.source_check import WHOLE
from rag_shared.sql import Sql


def derivable_sql(d: str = "d") -> Sql:
    """ⓐ2 에 쓸 수 있는 문서(그래프의 출처 · 사전). `d` 는 문서 표의 별칭."""
    return Sql(f"{d}.security_level <> '{GRADE_A}'")


def open_to_sql(dept: str, d: str = "d") -> Sql:
    """`protection.is_open_to` 와 같은 조건."""
    return Sql(f"{d}.allowed_depts && $?::text[]", ([dept, *WHOLE],))
