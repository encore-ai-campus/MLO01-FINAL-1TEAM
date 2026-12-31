"""게시하기 바로 전에, 검수를 거쳐야 하는지 한 번 더 봄(형식은 가리지 않음). 둘 중 하나라도 걸리면 검수.

① 접수 때의 근거와 견줌: 그사이 올린 사람의 역할이나 문서의 종류 · 등급이 바뀌었으면, 바뀐 값으로도 바로 게시할 수 있어도 검수.
② 지금의 계정과 설정으로 접수 때와 같은 판정(`evaluate_upload`)을 다시 부름.
이제 올릴 수 없는 사람(역할이나 부서가 바뀜, 계정이 꺼짐), 올린 사람을 모르는 작업,
읽지 못하는 설정도 검수로 봄: 워커가 쥔 앞의 값(`job_policy`)을 쓰면 그사이 켠 검수를 놓칠 수 있음.
"""
import logging
import os
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from rag_shared.auth_context import AuthContext, checked_admin_account
from rag_shared.current_version import KST
from rag_shared.errors import CheckFailed
from rag_shared.policy.document_view import reader
from rag_shared.policy.permission import granted
from rag_shared.policy_settings import read_policy
from rag_shared.source_check import security_level
from rag_shared.workflow_policy import UploadAnswer, evaluate_upload

log = logging.getLogger(__name__)
PUBLISHED_AT_ONCE = UploadAnswer(None)
# `rag_pipeline` 이 읽는 칸: 증분 20261227_05
UPLOADER_SQL = """
    SELECT role, dept_code, extra_depts,
           (SELECT c.relkind::text FROM pg_catalog.pg_class c
            JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
            WHERE n.nspname='upmutok_accounts' AND c.relname='hire') AS hire_relation
    FROM user_account WHERE user_id = $1 AND status = 'active'
"""


def _admin_view(ctx: AuthContext, account) -> AuthContext | None:
    """The process setting and installed schema must agree. No personnel table access."""
    if "hire_relation" not in account.keys():
        return None
    mode = os.environ.get("PIPE_WORKER_ACCOUNT_MODE")
    if mode == "direct_hire" and account["hire_relation"] == "r":
        return ctx.model_copy(update={"system_admin": True})
    if mode == "standard" and account["hire_relation"] is None:
        return ctx
    return None


async def review_is_on(conn, job, new: Mapping[str, Any], now: Mapping[str, Any] | None) -> bool:
    """`new` 는 올린 판의 머리말, `now` 는 새 판이면 지금 문서의 소관 · 종류 · 등급 · 허용 부서."""
    account = await conn.fetchrow(UPLOADER_SQL, job.uploaded_by)
    if account is None or _changed_since_intake(job, account["role"], now):
        return True
    policy, view, roles = [await _setting(conn, key, job.trace_id) for key in ("upload_review_permissions", "document_view_permissions", "roles")]
    if None in (policy, view, roles):
        return True
    ctx = AuthContext(principal_type="user", user_id=job.uploaded_by, status="ACTIVE", role=account["role"].upper(), dept_code=account["dept_code"],
                      extra_depts=account["extra_depts"], active_pack="", snapshot_at=datetime.now(KST))  # 팩은 이 판정에 쓰이지 않음
    # A new version also requires permission to read the existing document.
    try:
        admin = checked_admin_account(ctx)
    except CheckFailed:
        return True
    if now is not None and admin:
        checked = _admin_view(ctx, account)
        if checked is None:
            return True
        ctx = checked
    level = security_level(new, now and now["security_level"])
    return evaluate_upload(policy, granted(reader(ctx, view, roles), policy.rules), {**new, "security_level": level}, now) != PUBLISHED_AT_ONCE


def _changed_since_intake(job, role: str, now: Mapping[str, Any] | None) -> bool:
    """작업 행에 남긴 접수 때의 역할, 새 판이면 문서의 종류 · 등급이 지금과 다르거나 남아 있지 않은지(배포 전에 예약된 작업)."""
    if job.accepted_role != role or job.accepted_doc_type != (now and now["doc_type"]):
        return True
    return now is not None and (job.accepted_scope or {}).get("security_level") != now["security_level"]


async def _setting(conn, key: str, trace_id: str | None):
    """지금 저장된 값. 틀린 값이면 알리고 None."""
    try:
        return await read_policy(conn, key)
    except ValueError:
        log.warning("작업 설정 검증 실패, 검수 대기로 보냄", extra={"event": "worker.setting_invalid", "key": key, "trace_id": trace_id})
        return None
