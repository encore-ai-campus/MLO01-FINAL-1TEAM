"""문서를 연 일과 막은 일의 감사를 응답 뒤에 남김(원문 보기 · 관리 화면 · 신고 · AI 답변 · 사규 빌더 공용)."""
from rag_api.audit import service as audit
from rag_api.audit.later import write_later
from rag_shared.view_audit import denial_detail  # noqa: F401  서버 코드는 이 경로로 씀


def audit_later(pool, trace_id: str, actor, detail: dict, ip: str | None, action: str = "acl_denied") -> None:
    """감사(`acl_denied`, 성공한 원문 보기 `doc_view`)를 응답 경로 밖에서 씀. 있는데 못 보는 문서만 감사 INSERT 를 기다리면 응답 시간으로 문서가 있는지 드러남(검토).
    쓰지 못해도 응답은 그대로(write_later)."""
    write_later(pool, action, trace_id, lambda conn: audit.record(conn, action, actor, None, detail, ip))
