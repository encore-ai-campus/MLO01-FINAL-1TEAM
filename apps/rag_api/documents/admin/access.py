"""문서 관리를 부른 사람의 권한: 보이는 문서, 할 수 있는 일, 검수 화면. 막힘의 감사도 여기서 남김."""
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, get_args

from rag_api.contracts.common import ApiError
from rag_api.knowledge_engine.conflict_priority import Policy
from rag_api.shared.access_audit import audit_later
from rag_shared.policy import permission
from rag_shared.policy.document_view import blocks, can_view_doc_and_version
from rag_shared.policy.permission import Action, Decision, covers, decide
from rag_shared.policy.permission_sql import any_of, visible_clauses
from rag_shared.policy.protection import Gate
from rag_shared.policy.version_access import (  # noqa: F401  문서 관리는 이 이름으로 씀
    DocAccess, check_can_review, pending_version, review_access as _review_access, review_level, version_unseen_reason as _unseen_reason)
from rag_shared.sql import Sql
from rag_shared.policy_settings.answer_texts import DEFAULT_ANSWER_TEXTS
from rag_shared.policy_settings.document_permissions import ManageAction
from rag_shared.policy_settings.upload_review_permissions import UploadReviewPermissions
from rag_shared.version_lookup import not_found
from rag_shared.view_audit import denial_detail

_MANAGE_ACTIONS = tuple(map(Action, get_args(ManageAction)))
_VIA = {Action.ROLLBACK: "rollback", Action.REACTIVATE: "reactivate", Action.UPDATE_ACL: "acl", Action.CHANGE_OWNER: "acl", Action.APPROVE: "review"}  # 막혔을 때 감사의 길. 그 밖의 관리 행위는 `manage`
VIA_REVIEW = "review"  # 행위가 아닌 길: 상세 · 변경점 · 승인 · 반려 · 복원 결과


def via_of(action: Action) -> str:
    return _VIA.get(action, "manage")


@dataclass(frozen=True)
class Access(DocAccess):
    """문서 관리의 요청 하나."""
    review_policy: UploadReviewPermissions  # 자기가 올린 것의 승인 · 반려 금지
    trace_id: str
    ip: str | None = None
    conflict_policy: Policy = Policy("department", DEFAULT_ANSWER_TEXTS, {})  # 충돌 쌍의 기본 우선순위와 부서의 표시 이름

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


def can_view_rejection(who: Access, doc: Mapping[str, Any]) -> bool:
    """반려 이력 공개 범위(22차 3-1 · P1-1): 규칙이 허용하고, 그 문서를 볼 수 있을 때(`decide` 가 함께 봄)."""
    return decide(who.manage, Action.VIEW_REJECTIONS, doc).allowed


def can_view_version_rejection(who: Access, doc: Mapping[str, Any], version: Mapping[str, Any]) -> bool:
    """반려 판 한 건의 사유 공개 범위: 문서 권한과 그 판 머리말 열람 값(`can_view_doc_and_version`) 둘 다."""
    return can_view_rejection(who, doc) and can_view_doc_and_version(who.reader.view, doc, version["head"])
