"""되돌리기 · 되살리기가 문서에 남길 열람 값(6.1 · 6.2): 마지막으로 게시돼 있던 판을 되살리면 문서의 지금 값, 그 밖은
지금 값과 그 판 머리말 가운데 더 좁은 쪽. 판정은 `rag_shared.policy.restored_access`, 쓰는 것은 파이프라인(`worker_restore`)."""
from collections.abc import Mapping
from typing import Any

from rag_api.contracts.common import ApiError
from rag_api.contracts.documents_admin import RestoreAccess, RestoreAccessChange
from rag_api.documents.admin.access import Access
from rag_api.documents.admin.common import _conflict
from rag_shared.policy import ACCESS_KEYS, keeps_access, restored_access, version_scope
from rag_shared.policy.document_view import Reader, blocks, version_doc_type
from rag_shared.policy.permission import Action, Decision, decide, hidden
from rag_shared.policy.protection import Gate
from rag_shared.version_header import own_header

# 증분 20261226_03. 없는 DB 에서는 좁히는 작업이 실패로 끝나므로 접수에서 막음
CAN_NARROW_SQL = ("SELECT coalesce(has_function_privilege('rag_pipeline',"
                  " to_regprocedure('public.fn_narrow_document_access(character varying,text,text[])'), 'EXECUTE'), false)")


def version_refusal(who: Reader, kind: str, doc: Mapping[str, Any], target: Mapping[str, Any]) -> Decision | None:
    """그 판을 볼 수 없으면 볼 수 없는 문서와 같은 답. 지금 값을 그대로 두는 판은 문서의 값만 봄."""
    head = own_header(target["head"], doc["doc_id"])
    scope = None if keeps_access(kind, doc, target["version_id"], head) else version_scope(head)
    if scope is None or not blocks(Gate.HANDLE, who, {"security_level": scope[0], "allowed_depts": scope[1], "doc_type": version_doc_type(head)}):
        return None
    return hidden(scope[0])


async def access_after(conn, kind: str, doc: Mapping[str, Any], target: Mapping[str, Any]) -> dict[str, Any]:
    """그 판을 올린 뒤 문서의 열람 값. 정할 수 없으면 409."""
    head = own_header(target["head"], doc["doc_id"])
    after = restored_access(kind, doc, target["version_id"], head)
    if after is None and version_scope(head) is None:
        raise _conflict("RESTORE_ACL_UNREADABLE", "이 판의 머리말에서 보안 등급이나 열람 부서를 읽을 수 없어 다시 게시할 수 없습니다.")
    if after is None:
        raise _conflict("RESTORE_ACL_CONFLICT", "문서의 열람 부서와 이 판의 열람 부서가 겹치지 않아 다시 게시할 수 없습니다."
                        " 문서의 열람 부서를 이 판의 부서로 되돌려 놓고 이 판을 게시한 뒤, 다시 옮기면 됩니다.")
    if _changed(doc, after) and not await conn.fetchval(CAN_NARROW_SQL):
        raise ApiError(503, "SERVICE_UNAVAILABLE", "열람 범위를 좁히며 되돌리는 데 필요한 DB 함수가 아직 서버 DB 에 없습니다.")
    return after


def restored_document(doc: Mapping[str, Any], target: Mapping[str, Any], after: Mapping[str, Any]) -> dict[str, Any]:
    """그 판을 올린 뒤 문서의 종류 · 등급 · 열람 부서. 머리말의 종류를 읽을 수 없으면 지금 종류(워커와 같음)."""
    kind = version_doc_type(own_header(target["head"], doc["doc_id"]))
    return {"doc_type": kind or doc["doc_type"], "security_level": after["security_level"], "allowed_depts": after["allowed_depts"]}


def _changed(before: Mapping[str, Any], after: Mapping[str, Any]) -> bool:
    return any(before[key] != after[key] for key in ACCESS_KEYS)


def access_change(who: Access, doc: Mapping[str, Any], before: Mapping[str, Any] | None, after: Mapping[str, Any] | None) -> RestoreAccessChange | None:
    """화면에 알릴 앞뒤 열람 값. 그대로이거나 열람 값을 다루지 않는 작업(승인 · 옛 요청)이면 None.
    이전 열람 값은 이 문서의 열람 값을 바꿀 수 있는 사람에게만 보임(22차 3-1). 아니면 None."""
    if not after or not _changed(before, after):
        return None
    if not decide(who.manage, Action.UPDATE_ACL, doc, doc).allowed:
        return None
    old, new = (RestoreAccess(**{key: value[key] for key in ACCESS_KEYS}) for value in (before, after))
    return RestoreAccessChange(before=old, after=new)
