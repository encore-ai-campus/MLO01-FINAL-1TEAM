"""문서 관리를 부른 사람의 권한: 보이는 문서, 할 수 있는 일, 검수 화면. 막힘의 감사도 여기서 남김."""
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, NamedTuple, get_args

from rag_api.auth.context import AuthContext
from rag_api.contracts.common import ApiError
from rag_api.documents.service import not_found
from rag_api.knowledge_engine.conflict_priority import Policy
from rag_api.shared.access_audit import audit_later, denial_detail
from rag_shared.errors import NOT_ALLOWED
from rag_shared.policy import permission
from rag_shared.policy.document_view import Reader, Viewer, blocks, can_view, can_view_doc_and_version, can_view_version, passes_unseen, read_level, readable_depts, version_doc_type, version_level
from rag_shared.policy.permission import Action, Decision, Granted, covers, decide
from rag_shared.policy.permission_sql import any_of, visible_clauses
from rag_shared.policy.protection import Gate, denial_reason
from rag_shared.policy_settings.answer_texts import DEFAULT_ANSWER_TEXTS
from rag_shared.policy_settings.document_permissions import ManageAction
from rag_shared.policy_settings.upload_review_permissions import UploadReviewPermissions
from rag_shared.sql import Sql
from rag_shared.version_header import split_header
from rag_shared.workflow_policy import BATCH, PendingVersion, can_open_review

_MANAGE_ACTIONS = tuple(map(Action, get_args(ManageAction)))
_VIA = {Action.ROLLBACK: "rollback", Action.REACTIVATE: "reactivate", Action.UPDATE_ACL: "acl", Action.CHANGE_OWNER: "acl", Action.APPROVE: "review"}  # 막혔을 때 감사의 길. 그 밖의 관리 행위는 `manage`
VIA_REVIEW = "review"  # 행위가 아닌 길: 상세 · 변경점 · 승인 · 반려 · 복원 결과



def via_of(action: Action) -> str:
    return _VIA.get(action, "manage")


@dataclass(frozen=True)
class Access:
    """요청자와, 이 요청에 고정한 회사 규칙 가운데 그 사람에게 맞는 것."""
    reader: Reader
    manage: Granted  # 문서 관리 규칙
    review: Granted  # 승인 · 반려가 든 규칙만
    review_policy: UploadReviewPermissions  # 자기가 올린 것의 승인 · 반려 금지
    trace_id: str
    ip: str | None = None
    conflict_policy: Policy = Policy("department", DEFAULT_ANSWER_TEXTS, {})  # 충돌 쌍의 기본 우선순위와 부서의 표시 이름

    @property
    def ctx(self) -> AuthContext:
        return self.reader.ctx

    def reviews(self, doc: Mapping[str, Any]) -> bool:
        """검수 규칙이 이 문서에 닿고, 볼 수 있는 문서임(검수 대기 판이 있는지는 부르는 쪽이 봄)."""
        return any(covers(rule, self.ctx, doc) for rule in self.review.rules) and not blocks(Gate.REVIEW, self.reader, doc)

    def hide(self, pool, doc_id: str, via: str, reason: str | None) -> ApiError:
        """볼 수 없는 문서나 판: `acl_denied` 를 남기고, 던질 오류는 없는 문서와 같은 404."""
        audit_later(pool, self.trace_id, self.ctx.user_id, denial_detail(self.ctx, doc_id, via, reason, self.trace_id), self.ip)
        return not_found()

    def not_opened(self, pool, doc_id: str, via: str, unseen: str | None) -> ApiError:
        """관리할 문서를 번호로 찾지 못했을 때 던질 404. `unseen`(볼 수 없는 문서라는 까닭)이 있을 때만 감사에 남김(서비스 기획서 v2.0 46줄)."""
        return not_found() if unseen is None else self.hide(pool, doc_id, via, unseen)

    def refuse(self, pool, doc_id: str, action: Action, refused: Decision) -> ApiError:
        """던질 오류. 볼 수 없는 문서면 없는 문서와 같은 404. 보이는 문서면 403 이고, 규칙이 아니라 핵심 보호가 막았을 때만 감사에 남김."""
        if any((refused.hidden, refused.audited, refused.reason == "grade_a_denied")):
            missing = self.hide(pool, doc_id, via_of(action), refused.reason)
            if refused.hidden:
                return missing
        return ApiError(403, "ROLE_REQUIRED", "이 문서에 이 일을 할 권한이 없습니다.")


def manageable_docs(who: Access, *, review: bool, pending: bool = True) -> Sql:
    """이 사람에게 보이는 문서(`{scope}`): 관리 규칙의 문서, `review` 면 검수 규칙의 문서도(`pending` 이면 검수 대기 판이 있는 것만).
    볼 수 없는 문서는 여기서 빠지고, 번호로 부른 것이면 `Access.not_opened` 가 감사를 남김."""
    found = visible_clauses(who.manage)
    if review:
        waiting = " AND EXISTS (SELECT 1 FROM document_version pv WHERE pv.doc_id = d.doc_id AND pv.version_status = 'pending_review')"
        found += [Sql("(") + clause + Sql(waiting + ")") if pending else clause
                  for clause in visible_clauses(who.review, gate=Gate.REVIEW) if clause not in found]
    return any_of(found)


def allowed_actions(who: Access, doc: Mapping[str, Any], *, pending: bool) -> list[str]:
    """이 문서에 할 수 있는 관리 행위(화면의 버튼). 권한만 말하고 문서의 상태는 안 봄. 검수하느라 보이는 문서는 `browse` 뿐."""
    found = permission.allowed_actions(who.manage, doc, _MANAGE_ACTIONS)
    return found or (["browse"] if pending and who.reviews(doc) else [])


class ReviewAccess(NamedTuple):
    blocked: bool  # 404 + acl_denied(via=review)
    reason: str | None  # 볼 수 없으면 `denial_reason`, 머리말을 못 읽으면 header_unreadable(통과한 사람도 값이 있음)


def _review_access(who: Reader, doc: Mapping[str, Any], target: Mapping[str, Any], meta: Mapping[str, Any] | None = None) -> ReviewAccess:
    """검수 화면(변경점 · 반려 · 승인) 권한: 문서의 지금 열람 값과 대상 판 머리말(`target["head"]`, HEAD_CHARS 자)의 열람 값을 둘 다 봄(19차 39줄).
    어느 한쪽이든 볼 수 없거나 머리말을 못 읽으면(닫힘 쪽) `Gate.REVIEW` 를 지나가는 사람만 통과. `meta` 는 부르는 쪽이 이미 읽은 `target["head"]` 의 머리말."""
    if meta is None:
        meta = split_header(target["head"])[0]
    reason = _unseen_reason(who.view, doc, meta)
    return ReviewAccess(reason is not None and not passes_unseen(Gate.REVIEW, who), reason)


def _unseen_reason(v: Viewer, doc: Mapping[str, Any], meta: Mapping[str, Any]) -> str | None:
    level = doc["security_level"]
    if not can_view(v, doc):
        return denial_reason(level)
    if can_view_version(v, meta, level):
        return None
    return denial_reason(version_level(meta, level)) if readable_depts(meta) else "header_unreadable"


def can_view_rejection(who: Access, doc: Mapping[str, Any]) -> bool:
    """반려 이력 공개 범위(22차 3-1 · P1-1): 규칙이 허용하고, 그 문서를 볼 수 있을 때(`decide` 가 함께 봄)."""
    return decide(who.manage, Action.VIEW_REJECTIONS, doc).allowed


def can_view_version_rejection(who: Access, doc: Mapping[str, Any], version: Mapping[str, Any]) -> bool:
    """반려 판 한 건의 사유 공개 범위(12-31 사용자, #237 검토 4): 문서 권한과 그 판 머리말 열람 값(`can_view_doc_and_version`) 둘 다."""
    return can_view_rejection(who, doc) and can_view_doc_and_version(who.reader.view, doc, version["head"])


def pending_version(doc: Mapping[str, Any], target: Mapping[str, Any], meta: Mapping[str, Any] | None = None) -> PendingVersion:
    """검수 규칙과 견줄 대기 판의 값. 목록 · 버튼 · 승인 · 반려 · 변경점 · 바뀐 글이 모두 이것으로 물음: 머리말은 `_review_access` 처럼
    `target["head"]` 에서만 읽고(`meta` 는 이미 읽은 것), 종류나 등급이 없거나 틀리면 문서의 지금 값.
    이관 명령으로 넣은 판은 올린 사람을 비움: 명령을 돌린 사람이 쓴 글이 아니라, 자기가 올린 것의 승인 금지를 묻지 않음."""
    if meta is None:
        meta = split_header(target["head"])[0]
    return PendingVersion(version_doc_type(meta) or doc["doc_type"], version_level(meta, doc["security_level"]),
                          None if target["via"] == BATCH else target["uploaded_by"])


def review_level(doc: Mapping[str, Any], target: Mapping[str, Any]) -> str:
    """검수 화면의 글(변경점 · 바뀐 글)을 읽은 기록의 등급: 문서와 그 판(`read_level`) 가운데 엄한 쪽."""
    return min(doc["security_level"], read_level(split_header(target["head"])[0], doc["security_level"]))


def check_can_review(who: Access, doc: Mapping[str, Any], target: Mapping[str, Any]) -> None:
    """검수 규칙이 이 판의 승인이나 반려를 여는지(변경점 · 바뀐 글 받기). 아니면 403. 판을 볼 수 있는지는 `_review_access`."""
    if not can_open_review(who.review, doc, pending_version(doc, target)):
        raise ApiError(403, "ROLE_REQUIRED", NOT_ALLOWED)
