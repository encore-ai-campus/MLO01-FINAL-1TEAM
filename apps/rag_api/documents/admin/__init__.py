"""문서 관리 API 비즈니스 로직 패키지 파사드(documents_admin.md §2~§7).

기존 단일 모듈(`rag_api.documents.admin`)의 모든 공개 심볼과 `rag_shared.audit` 모듈을 재수출합니다.
"""
from rag_api.documents.admin.acl import rollback_acl, set_discoverable, update_acl
from rag_api.documents.admin.access import Access, can_view_rejection
from rag_api.documents.admin.common import diff_markdown
from rag_api.documents.admin.markdown import get_version_markdown
from rag_api.documents.admin.mutations import (
    abandon_document,
    expire_document,
    extend_document,
    reject_version,
    unpublish_document,
    verify_document,
)
from rag_api.documents.admin.queries import get_document, get_version_diff, list_documents
from rag_api.documents.admin.restore import approve_version, get_restore_job, reactivate_version, rollback_version
from rag_api.documents.admin.view import build_document
from rag_api.shared.reasons import check_reason
from rag_shared import audit

__all__ = [
    "Access",
    "abandon_document",
    "approve_version",
    "audit",
    "build_document",
    "can_view_rejection",
    "check_reason",
    "diff_markdown",
    "expire_document",
    "extend_document",
    "get_document",
    "get_restore_job",
    "get_version_diff",
    "get_version_markdown",
    "list_documents",
    "reactivate_version",
    "reject_version",
    "rollback_acl",
    "rollback_version",
    "set_discoverable",
    "unpublish_document",
    "update_acl",
    "verify_document",
]
