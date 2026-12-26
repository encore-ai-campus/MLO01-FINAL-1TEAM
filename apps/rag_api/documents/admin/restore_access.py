"""되돌리기 · 되살리기가 문서에 남길 열람 값(6.1 · 6.2): 문서의 지금 값과 그 판 머리말 가운데 더 좁은 쪽. 판정은 `rag_shared.policy.narrower_access`,
쓰는 것은 파이프라인(`worker_restore`)."""
from collections.abc import Mapping
from typing import Any

from rag_api.auth.context import AuthContext
from rag_api.contracts.common import ApiError
from rag_api.contracts.documents_admin import RestoreAccess, RestoreAccessChange
from rag_api.documents.admin.common import _conflict
from rag_api.documents.service import audit_later, denial_detail, not_found
from rag_shared.policy import ACCESS_KEYS, narrower_access, version_scope
from rag_shared.policy.protection import Gate, blocks
from rag_shared.version_header import own_header

# 증분 20261226_03. 없는 DB 에서는 좁히는 작업이 실패로 끝나므로 접수에서 막음
CAN_NARROW_SQL = ("SELECT coalesce(has_function_privilege('rag_pipeline',"
                  " to_regprocedure('public.fn_narrow_document_access(character varying,text,text[])'), 'EXECUTE'), false)")


async def restored_access(conn, pool, ctx: AuthContext, doc: Mapping[str, Any], target: Mapping[str, Any], via: str,
                          trace_id: str, ip: str | None) -> dict[str, Any]:
    """그 판을 올린 뒤 문서의 열람 값. 요청자가 그 판의 소속 밖 A급이면 지금 문서와 같은 404 + `acl_denied`, 정할 수 없으면 409."""
    doc_id = doc["doc_id"]
    head = own_header(target["head"], doc_id)
    scope = version_scope(head)
    if scope is None:
        raise _conflict("RESTORE_ACL_UNREADABLE", "이 판의 머리말에서 보안 등급이나 열람 부서를 읽을 수 없어 되돌릴 수 없습니다.")
    if blocks(Gate.HANDLE, ctx, {"security_level": scope[0], "allowed_depts": scope[1], "dept_owner": doc["dept_owner"]}):
        audit_later(pool, trace_id, ctx.user_id, denial_detail(ctx, doc_id, via, "grade_a_denied", trace_id), ip)
        raise not_found()
    after = narrower_access(doc, head)
    if after is None:
        raise _conflict("RESTORE_ACL_CONFLICT", "문서의 열람 부서와 이 판의 열람 부서가 겹치지 않아 되돌릴 수 없습니다.")
    if access_change(doc, after) is not None and not await conn.fetchval(CAN_NARROW_SQL):
        raise ApiError(503, "SERVICE_UNAVAILABLE", "열람 범위를 좁히며 되돌리는 데 필요한 DB 함수가 아직 서버 DB 에 없습니다.")
    return after


def access_change(before: Mapping[str, Any] | None, after: Mapping[str, Any] | None) -> RestoreAccessChange | None:
    """화면에 알릴 앞뒤 열람 값. 그대로이거나 열람 값을 다루지 않는 작업(승인 · 옛 요청)이면 None."""
    if before is None or after is None or all(before[key] == after[key] for key in ACCESS_KEYS):
        return None
    old, new = (RestoreAccess(**{key: value[key] for key in ACCESS_KEYS}) for value in (before, after))
    return RestoreAccessChange(before=old, after=new)
