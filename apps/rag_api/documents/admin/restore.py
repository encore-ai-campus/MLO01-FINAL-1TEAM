"""문서 관리 파이프라인 복원 작업 4종(4.1 승인 · 6.1 되돌리기 · 6.2 되살리기 · 6.3 복원 결과)."""
import json
from collections.abc import Mapping
from datetime import date
from typing import Any
from uuid import UUID

from rag_api.contracts.common import ApiError
from rag_api.contracts.documents_admin import (
    OptionalReasonRequest,
    ReactivateVersionRequest,
    RestoreAccessChange,
    RestoreJobAcceptedResponse,
    RestoreJobStatusResponse,
    RollbackVersionRequest,
)
from rag_api.documents.admin.access import Access, VIA_REVIEW, _review_access, manageable_docs, pending_version
from rag_api.documents.admin.common import (
    ENQUEUE_RESTORE_JOB_SQL,
    EXISTING_RESTORE_JOB_SQL,
    GET_ACTIVE_RESTORE_JOB_SQL,
    GET_FINISHED_RESTORE_JOB_SQL,
    _conflict,
    _fetch_managed,
    _fetch_reviewed,
    _find_current,
    _iso_date,
    _review_version_changed,
    _to_kst,
)
from rag_api.documents.admin.findings import HAS_SALARY_SQL
from rag_api.documents.admin.restore_access import access_change, access_after, restored_document, version_refusal
from rag_api.documents.service import not_found
from rag_api.shared.reasons import check_reason
from rag_shared import audit
from rag_shared.current_version import today_kst
from rag_shared.policy import ACCESS_KEYS
from rag_shared.policy.permission import Action, decide
from rag_shared.policy.document_view import not_view_sql
from rag_shared.policy.protection import denial_reason
from rag_shared.policy_settings.input_pii_policy import InputPiiPolicy
from rag_shared.source_check import approval_scope_fits
from rag_shared.sql import render
from rag_shared.version_header import split_header
from rag_shared.workflow_policy import evaluate_review, own_upload_refusal, review_decision


def _restore_before_snapshot(doc: Mapping[str, Any], db_cur: Mapping[str, Any] | None) -> dict[str, Any]:
    return {
        "current_version_id": str(doc["current_version_id"]) if doc["current_version_id"] is not None else None,
        "current_effective_to": _iso_date(db_cur["effective_to"]) if db_cur is not None else None,
        "security_level": doc["security_level"],
        "allowed_depts": list(doc["allowed_depts"]),
        "is_discoverable": doc["is_discoverable"],
        "dept_owner": doc["dept_owner"],
    }


def _restore_accepted(job_id: UUID, warnings: list[str], trace_id: str, change: RestoreAccessChange | None = None) -> RestoreJobAcceptedResponse:
    return RestoreJobAcceptedResponse(
        job_id=job_id,
        status_url=f"/admin/v1/documents/restore-jobs/{job_id}",
        access_change=change,
        warnings=warnings,
        trace_id=trace_id,
    )


async def _enqueue_restore_job(
    conn,
    kind: str,
    doc: Mapping[str, Any],
    base_cur: Mapping[str, Any] | None,
    target: Mapping[str, Any],
    who: Access,
    masked_reason: str | None,
    *,
    extra: dict[str, Any] | None = None,
) -> UUID:
    """복원 작업 적재 + 신규 적재 시에만 같은 트랜잭션에 감사 기록. 같은 문서 · 대상 판의 끝나지 않은 작업이 있으면
    요청 내용(종류 · 요청 때 스냅샷 · 바뀔 열람 값 · 되살리기 종료일)이 그 작업의 요청 감사와 같을 때만 기존 job_id(감사 0건),
    다르거나 요청 감사를 못 찾으면 409 RESTORE_IN_PROGRESS(detail.job_id). 사유 · 요청자는 견주지 않음."""
    doc_id = doc["doc_id"]
    snapshot = _restore_before_snapshot(doc, base_cur)
    extra = dict(extra or {})
    after = extra.pop("after", None)
    # 열람 값 칸에는 바뀔 값, `before` 에는 요청 때 값. `before` 를 모르는 옛 워커는 열람 값 칸을 문서와 견주므로 좁아지는 작업을 스스로 건너뜀
    access = {**after, "before": {key: snapshot[key] for key in ACCESS_KEYS}} if after else {}
    payload: dict[str, Any] = {
        "kind": kind, "doc_id": doc_id, "version_id": str(target["version_id"]),
        **snapshot, **access, **extra, "requested_by": str(who.ctx.user_id) if who.ctx.user_id is not None else None,
    }
    audit_detail: dict[str, Any] = {
        "doc_id": doc_id, "version_id": str(target["version_id"]), "doc_version": target["doc_version"],
        "deferred": True, "before": snapshot, "after": after, **extra, "trace_id": who.trace_id,
    }
    if masked_reason is not None:
        audit_detail["reason"] = masked_reason
    encoded = json.dumps(payload, ensure_ascii=False)
    for _ in range(2):
        job_id = await conn.fetchval(ENQUEUE_RESTORE_JOB_SQL, doc_id, target["version_id"], encoded, who.trace_id)
        if job_id is not None:
            await audit.record(conn, f"doc_{kind}", who.ctx.user_id, None, {**audit_detail, "job_id": str(job_id)}, who.ip)
            return job_id
        existing = await conn.fetchval(EXISTING_RESTORE_JOB_SQL, doc_id, target["version_id"])
        if existing is not None:
            prior = await audit.get_restore_request_audit(conn, existing)
            asked = (kind, snapshot, after, extra.get("effective_to"))
            if prior is None or (prior["kind"], prior["before"], prior["after"], prior["effective_to"]) != asked:
                raise _conflict("RESTORE_IN_PROGRESS", "내용이 다른 복원 작업이 진행 중입니다.", job_id=str(existing))
            return existing
    raise _conflict("RESTORE_RACE", "진행 중인 복원 작업 상태를 확인하지 못했습니다.")


async def approve_version(
    pool,
    doc_id: str,
    version_id: UUID,
    body: OptionalReasonRequest,
    who: Access,
    *,
    pii_policy: InputPiiPolicy,
) -> RestoreJobAcceptedResponse:
    """4.1 검수 대기 판 승인(202). 쓰인 글 그대로 게시하므로, 특정 사람의 급여가 걸린 판은 사유가 있어야 함. DB 원본 current_version_id · 소관 부서 · 열람 값을 작업에 담아 넘김."""
    masked_reason, warnings = check_reason(body.reason, pii_policy)

    async with pool.acquire() as conn, conn.transaction():
        doc, versions = await _fetch_reviewed(pool, conn, who, doc_id)
        target = next((v for v in versions if v["version_id"] == version_id), None)
        if target is None:
            raise not_found()

        target_meta = split_header(target["head"])[0]
        access = _review_access(who.reader, doc, target, target_meta)
        if access.blocked:
            raise who.hide(pool, doc_id, VIA_REVIEW, access.reason)

        if target["version_status"] != "pending_review":
            raise _review_version_changed(target["version_status"])

        waiting = pending_version(doc, target, target_meta)
        if not (decision := review_decision(who.review, Action.APPROVE, doc, waiting)).allowed:
            raise who.refuse(pool, doc_id, Action.APPROVE, decision)
        if refused := own_upload_refusal(who.review_policy, who.review, Action.APPROVE, waiting):
            raise ApiError(403, "ROLE_REQUIRED", refused)
        if not approval_scope_fits(doc, target_meta):
            raise _conflict("APPROVAL_ACL_CONFLICT", "게시 전에 문서와 검수 대기 판의 열람 범위를 확인해 주세요.")

        if masked_reason is None and await conn.fetchval(HAS_SALARY_SQL, version_id, pii_policy.salary_person_score):
            raise ApiError(422, "VALIDATION_FAILED", "특정 사람의 급여로 보이는 금액이 있는 판입니다. 그대로 게시해도 되는 까닭을 사유에 적어 주세요.", {"field": "reason"})

        db_cur = next((v for v in versions if v["version_id"] == doc["current_version_id"]), None)
        job_id = await _enqueue_restore_job(conn, "approve", doc, db_cur, target, who, masked_reason)

    return _restore_accepted(job_id, warnings, who.trace_id)


async def rollback_version(
    pool,
    doc_id: str,
    body: RollbackVersionRequest,
    who: Access,
    *,
    today: date | None = None,
    pii_policy: InputPiiPolicy,
) -> RestoreJobAcceptedResponse:
    """6.1 직전 보관 판(N-1)으로 되돌리기(202). 볼 수 없는 문서 · 판은 404 + acl_denied(via=rollback)."""
    masked_reason, warnings = check_reason(body.reason, pii_policy)
    day = today or today_kst()

    async with pool.acquire() as conn, conn.transaction():
        doc, versions = await _fetch_managed(pool, conn, who, doc_id, Action.ROLLBACK)

        cur = _find_current(doc, versions, day)
        if cur is None or cur["version_id"] != body.current_version_id:
            raise _conflict("CURRENT_CHANGED", "현행 판이 화면에서 보던 판과 다릅니다.")

        previous = next(
            (v for v in versions if v["version_status"] == "archived" and v["version_key"] < cur["version_key"]),
            None,
        )
        if previous is None:
            raise _conflict("NO_PREVIOUS", "되돌릴 이전 보관 판이 없습니다.")
        if previous["pii_purged_at"] is not None:
            raise _conflict("PII_PURGED", "퇴사자 폐기로 치환된 판은 되돌릴 수 없습니다.")

        if refused := version_refusal(who.reader, "rollback", doc, previous):
            raise who.refuse(pool, doc_id, Action.ROLLBACK, refused)
        after = await access_after(conn, "rollback", doc, previous)
        if not (decision := decide(who.manage, Action.ROLLBACK, doc, restored_document(doc, previous, after))).allowed:
            raise who.refuse(pool, doc_id, Action.ROLLBACK, decision)
        job_id = await _enqueue_restore_job(conn, "rollback", doc, cur, previous, who, masked_reason, extra={"after": after})

    return _restore_accepted(job_id, warnings, who.trace_id, access_change(who, doc, doc, after))


async def reactivate_version(
    pool,
    doc_id: str,
    body: ReactivateVersionRequest,
    who: Access,
    *,
    today: date | None = None,
    pii_policy: InputPiiPolicy,
) -> RestoreJobAcceptedResponse:
    """6.2 보관 판 되살리기(202). 볼 수 없는 문서 · 판은 404 + acl_denied(via=reactivate)."""
    day = today or today_kst()
    if body.effective_to is not None and body.effective_to < day:
        raise ApiError(422, "VALIDATION_FAILED", "effective_to: 오늘 이후 날짜여야 합니다.", {"field": "effective_to"})
    masked_reason, warnings = check_reason(body.reason, pii_policy)

    async with pool.acquire() as conn, conn.transaction():
        doc, versions = await _fetch_managed(pool, conn, who, doc_id, Action.REACTIVATE)

        target = next((v for v in versions if v["version_id"] == body.version_id), None)
        if target is None:
            raise not_found()

        if any(v["version_status"] == "active" for v in versions):
            raise _conflict("HAS_ACTIVE", "활성 판이 있는 문서는 되살릴 수 없습니다.")
        if target["version_status"] != "archived":
            raise _conflict("NOT_ARCHIVED", "보관(archived) 상태의 판만 되살릴 수 있습니다.")
        if target["pii_purged_at"] is not None:
            raise _conflict("PII_PURGED", "퇴사자 폐기로 치환된 판은 되살릴 수 없습니다.")

        if refused := version_refusal(who.reader, "reactivate", doc, target):
            raise who.refuse(pool, doc_id, Action.REACTIVATE, refused)
        after = await access_after(conn, "reactivate", doc, target)
        if not (decision := decide(who.manage, Action.REACTIVATE, doc, restored_document(doc, target, after))).allowed:
            raise who.refuse(pool, doc_id, Action.REACTIVATE, decision)
        db_cur = next((v for v in versions if v["version_id"] == doc["current_version_id"]), None)
        job_id = await _enqueue_restore_job(
            conn, "reactivate", doc, db_cur, target, who, masked_reason,
            extra={"after": after, "effective_to": _iso_date(body.effective_to)},
        )

    return _restore_accepted(job_id, warnings, who.trace_id, access_change(who, doc, doc, after))


async def _job_not_opened(pool, conn, who: Access, job_id: UUID) -> ApiError:
    """문서 번호로 부른 `Access.not_opened` 와 같은 일을 작업 번호로. 어느 표에 있든 둘 다 읽어 조회 횟수가 같음."""
    unseen = None
    for template in (GET_ACTIVE_RESTORE_JOB_SQL, GET_FINISHED_RESTORE_JOB_SQL):
        sql, args = render(template, scope=not_view_sql(who.reader.view), job_id=job_id)
        unseen = await conn.fetchrow(sql, *args) or unseen
    return not_found() if unseen is None else who.hide(pool, unseen["doc_id"], VIA_REVIEW, denial_reason(unseen["security_level"]))


async def get_restore_job(
    pool,
    job_id: UUID,
    who: Access,
) -> RestoreJobStatusResponse:
    """6.3 복원 작업 결과 조회. 작업 표 → 결과 표 순으로 읽고, 종류 · 대상 판 · 요청 시각은 감사에서 읽음."""
    scope = manageable_docs(who, review=True, pending=False)
    async with pool.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
        a_sql, a_args = render(GET_ACTIVE_RESTORE_JOB_SQL, scope=scope, job_id=job_id)
        active = await conn.fetchrow(a_sql, *a_args)
        finished = None
        if active is None:
            f_sql, f_args = render(GET_FINISHED_RESTORE_JOB_SQL, scope=scope, job_id=job_id)
            finished = await conn.fetchrow(f_sql, *f_args)
            if finished is None:
                raise await _job_not_opened(pool, conn, who, job_id)
        row = active if active is not None else finished
        req_audit = await audit.get_restore_request_audit(conn, job_id)

    job_kind = req_audit["kind"] if req_audit is not None else None
    if not decide(who.manage, Action.BROWSE, row).allowed:  # 검수하는 사람은 승인 작업만
        if job_kind != "approve":
            raise not_found()
        if evaluate_review(who.review_policy, who.review, Action.APPROVE, row) is not None:
            raise not_found()

    if active is not None:
        doc_id = active["doc_id"]
        state = "processing" if active["job_status"] == "processing" else "queued"
        result_code = None
        target_version_id = active["target_version_id"]
        requested_at = _to_kst(req_audit["requested_at"] if req_audit is not None else active["created_at"])
        finished_at = None
    else:
        doc_id = finished["doc_id"]
        outcome = finished["outcome"]
        state = outcome if outcome in ("done", "skipped", "failed") else "failed"
        result_code = finished["result_code"]
        target_version_id = (
            req_audit["target_version_id"]
            if req_audit is not None and req_audit["target_version_id"] is not None
            else finished["version_id"]
        )
        requested_at = _to_kst(req_audit["requested_at"]) if req_audit is not None else None
        finished_at = _to_kst(finished["finished_at"])

    return RestoreJobStatusResponse(
        job_id=job_id,
        doc_id=doc_id,
        kind=req_audit["kind"] if req_audit is not None else None,
        target_version_id=target_version_id,
        state=state,
        result_code=result_code,
        requested_at=requested_at,
        finished_at=finished_at,
        access_change=access_change(who, row, req_audit["before"], req_audit["after"]) if req_audit is not None else None,
        trace_id=who.trace_id,
    )
