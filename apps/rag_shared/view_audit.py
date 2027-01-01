"""문서를 연 일(`doc_view`)과 막은 일(`acl_denied`)의 감사에 적는 칸(audit.md 2절). APP · 접수 앱 공용이고, 쓰는 것은 부르는 앱."""
from dataclasses import dataclass
from uuid import UUID

from rag_shared.auth_context import AuthContext
from rag_shared.policy.document_view import other_dept


@dataclass(frozen=True)
class Opened:
    """글을 보여 준 판 하나. `level` 은 그 글의 등급, `via` 는 연 길."""
    doc_id: str
    dept_owner: str
    version_id: UUID
    doc_version: str
    level: str
    via: str

    def detail(self, ctx: AuthContext, trace_id: str, **more: str) -> dict:
        """감사 `doc_view` 의 상세(audit.md 2절)."""
        return {"doc_id": self.doc_id, "version_id": str(self.version_id), "doc_version": self.doc_version, "security_level": self.level, "via": self.via,
                "other_dept": other_dept(ctx, self.dept_owner), **more, "trace_id": trace_id}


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
