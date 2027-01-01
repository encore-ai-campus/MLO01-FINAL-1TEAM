"""문서의 판 하나를 검수하거나 고쳐 다시 올리려는 사람의 권한(APP · 접수 앱 공용): 보이는 문서, 그 판을 볼 수 있는지, 검수할 수 있는지."""
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, NamedTuple

from rag_shared.auth_context import AuthContext
from rag_shared.errors import NOT_ALLOWED, ApiError
from rag_shared.policy.document_view import Reader, Viewer, can_view, can_view_version, passes_unseen, read_level, readable_depts, version_doc_type, version_level
from rag_shared.policy.permission import Granted
from rag_shared.policy.permission_sql import any_of, visible_clauses
from rag_shared.policy.protection import Gate, denial_reason
from rag_shared.sql import Sql
from rag_shared.version_header import split_header
from rag_shared.workflow_policy import BATCH, PendingVersion, can_open_review


@dataclass(frozen=True)
class DocAccess:
    """요청자와, 이 요청에 고정한 회사 규칙 가운데 그 사람에게 맞는 것."""
    reader: Reader
    manage: Granted  # 문서 관리 규칙
    review: Granted  # 승인 · 반려가 든 규칙만

    @property
    def ctx(self) -> AuthContext:
        return self.reader.ctx


def manageable_docs(who: DocAccess, *, review: bool, pending: bool = True) -> Sql:
    """이 사람에게 보이는 문서(`{scope}`): 관리 규칙의 문서, `review` 면 검수 규칙의 문서도(`pending` 이면 검수 대기 판이 있는 것만).
    볼 수 없는 문서는 여기서 빠지고, 번호로 부른 것이면 부르는 앱이 감사를 남김."""
    found = visible_clauses(who.manage)
    if review:
        waiting = " AND EXISTS (SELECT 1 FROM document_version pv WHERE pv.doc_id = d.doc_id AND pv.version_status = 'pending_review')"
        found += [Sql("(") + clause + Sql(waiting + ")") if pending else clause
                  for clause in visible_clauses(who.review, gate=Gate.REVIEW) if clause not in found]
    return any_of(found)


class ReviewAccess(NamedTuple):
    blocked: bool  # 404 + acl_denied(via=review)
    reason: str | None  # 볼 수 없으면 `denial_reason`, 머리말을 못 읽으면 header_unreadable(통과한 사람도 값이 있음)


def review_access(who: Reader, doc: Mapping[str, Any], target: Mapping[str, Any], meta: Mapping[str, Any] | None = None) -> ReviewAccess:
    """검수 화면(변경점 · 반려 · 승인) 권한: 문서의 지금 열람 값과 대상 판 머리말(`target["head"]`, HEAD_CHARS 자)의 열람 값을 둘 다 봄(19차 39줄).
    어느 한쪽이든 볼 수 없거나 머리말을 못 읽으면(닫힘 쪽) `Gate.REVIEW` 를 지나가는 사람만 통과. `meta` 는 부르는 쪽이 이미 읽은 `target["head"]` 의 머리말."""
    if meta is None:
        meta = split_header(target["head"])[0]
    reason = version_unseen_reason(who.view, doc, meta)
    return ReviewAccess(reason is not None and not passes_unseen(Gate.REVIEW, who), reason)


def version_unseen_reason(v: Viewer, doc: Mapping[str, Any], meta: Mapping[str, Any]) -> str | None:
    level = doc["security_level"]
    if not can_view(v, doc):
        return denial_reason(level)
    if can_view_version(v, meta, level):
        return None
    return denial_reason(version_level(meta, level)) if readable_depts(meta) else "header_unreadable"


def pending_version(doc: Mapping[str, Any], target: Mapping[str, Any], meta: Mapping[str, Any] | None = None) -> PendingVersion:
    """검수 규칙과 견줄 대기 판의 값. 목록 · 버튼 · 승인 · 반려 · 변경점 · 바뀐 글이 모두 이것으로 물음: 머리말은 `review_access` 처럼
    `target["head"]` 에서만 읽고(`meta` 는 이미 읽은 것), 종류나 등급이 없거나 틀리면 문서의 지금 값.
    이관 명령으로 넣은 판은 올린 사람을 비움: 명령을 돌린 사람이 쓴 글이 아니라, 자기가 올린 것의 승인 금지를 묻지 않음."""
    if meta is None:
        meta = split_header(target["head"])[0]
    return PendingVersion(version_doc_type(meta) or doc["doc_type"], version_level(meta, doc["security_level"]),
                          None if target["via"] == BATCH else target["uploaded_by"])


def review_level(doc: Mapping[str, Any], target: Mapping[str, Any]) -> str:
    """검수 화면의 글(변경점 · 바뀐 글)을 읽은 기록의 등급: 문서와 그 판(`read_level`) 가운데 엄한 쪽."""
    return min(doc["security_level"], read_level(split_header(target["head"])[0], doc["security_level"]))


def check_can_review(who: DocAccess, doc: Mapping[str, Any], target: Mapping[str, Any]) -> None:
    """검수 규칙이 이 판의 승인이나 반려를 여는지(변경점 · 바뀐 글 받기). 아니면 403. 판을 볼 수 있는지는 `review_access`."""
    if not can_open_review(who.review, doc, pending_version(doc, target)):
        raise ApiError(403, "ROLE_REQUIRED", NOT_ALLOWED)
