"""문서를 연 일과 막은 일의 감사를 응답 뒤에 남김(원문 보기 · 관리 화면 · 신고 · AI 답변 · 사규 빌더 공용)."""
from rag_api.audit import service as audit
from rag_api.audit.later import write_later
from rag_api.auth.context import AuthContext


def audit_later(pool, trace_id: str, actor, detail: dict, ip: str | None, action: str = "acl_denied") -> None:
    """감사(`acl_denied`, 성공한 원문 보기 `doc_view`)를 응답 경로 밖에서 씀. 있는데 못 보는 문서만 감사 INSERT 를 기다리면 응답 시간으로 문서가 있는지 드러남(검토).
    쓰지 못해도 응답은 그대로(write_later)."""
    write_later(pool, action, trace_id, lambda conn: audit.record(conn, action, actor, None, detail, ip))


def denial_detail(ctx: AuthContext, doc_id: str, via: str, reason: str, trace_id: str, doc_version: str | None = None) -> dict:
    """`acl_denied` 감사의 detail(audit.md:26, 16차 회신 Doc 1 #1): 경로 · 이유 · 요청자 역할(소문자, 없으면 null), 지난 판이면 그 판.
    reason: `grade_a_denied`(막은 쪽이 A급: 문서 문 거부 · 골라 묻기는 현행 문서 등급, 지난 판 머리말 거부는 그 판 머리말 등급 —
    머리말에 등급이 없거나 A~D 밖이면 현행 문서 등급, `version_level`) ·
    `dept_forbidden`(열람 범위 밖) · `header_unreadable`(머리말을 읽을 수 없는 지난 판)."""
    detail = {"doc_id": doc_id, "trace_id": trace_id, "actor_role": ctx.role.lower() if ctx.role else None,
              "reason": reason, "via": via}
    if doc_version is not None:
        detail["doc_version"] = doc_version
    return detail
