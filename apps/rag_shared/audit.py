"""이벤트 로그(`auth_audit_log`) 쓰기와 문서 관리용 감사 읽기 — 서버와 파이프라인 앱이 같이 씀(audit.md, architecture.md 7.3).
`auth_audit_log` SQL 은 정적 검사(`test_static.py`)에 따라 이 파일에만 두며, 문서 관리용 읽기 도우미(`latest_doc_rejections`·`version_rejections`·`get_audit_log`·`get_restore_request_audit`)와 퇴사자 폐기 · 계정 찾기의 읽기(`last_account_events`)와 감사 조회 화면의 읽기(`fetch_logs`·`iter_logs`)와 감사 조회 · 신고 검수가 같이 쓰는 보관 범위(`partition_ranges`)도 여기에 둡니다. 내 가입 신청의 마지막 메시지는 해당 기능 구현 때 정리합니다.

`record` 는 부르는 쪽의 트랜잭션 연결로 씁니다: 감사와 같이 바뀌는 쓰기는 같은 트랜잭션이라 감사를 못 쓰면 변경도 되돌아갑니다.
`try_record` 는 상태를 바꾸지 않는 기록(업로드 입구의 `acl_denied`)용입니다(API 의 `acl_denied`·`doc_view` 는 응답 뒤에, `qa_answer` 는 응답 전에 `rag_api/audit/later.py`. `login` 은 로그인의 트랜잭션 안에서): 쓰지 못해도 요청을 진행하고 서버 로그에 코드·trace_id 만 남깁니다.
"""
import json
import logging
from collections.abc import Collection
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import NamedTuple
from uuid import UUID

import asyncpg
from starlette.requests import Request

from rag_shared import metrics
from rag_shared.errors import ApiError
from rag_shared.sql import Sql, render

log = logging.getLogger(__name__)

# 감사 액션 36종(경계 계약 1.3: init_v2.4.sql 주석의 28종 + 12-20 policy_update · ojt_update + 12-21 golden_export + 12-26 qa_answer
# + 12-27 offboarding_purge: 사람이 퇴사자 폐기를 짚음 · original_mark: 사람이 원본이 저장소에 없다고 · 다시 있다고 적음
# + 12-28 relation_update: 관계를 등록 · 고침 · 되살림 · dept_update: 부서를 만듦 · 고침 · 끔).
# DB 에 CHECK 가 없어 앱이 거름
AUDIT_ACTIONS = (
    "signup", "approve", "deactivate", "reactivate", "role_dept_change", "login", "acl_denied",
    "signup_revision_requested", "signup_reject", "doc_approve", "doc_reject", "doc_abandon", "doc_unpublish",
    "doc_verify", "doc_extend", "doc_expire", "doc_reactivate", "doc_acl_update", "doc_acl_rollback", "doc_rollback",
    "review_revoke", "builder_publish", "pack_switch", "dict_update", "relation_type_update", "doc_view", "doc_upload",
    "audit_log_view", "golden_export", "policy_update", "ojt_update", "qa_answer", "offboarding_purge", "original_mark",
    "relation_update", "dept_update",
)
# `acl_denied` 의 detail_json.reason(22차 회신 1-3, `account_expired` 는 23차 73줄)
DENIAL_REASONS = ("dept_forbidden", "grade_a_denied", "not_found", "role_required", "header_unreadable", "account_expired")
metrics.audit_lists(AUDIT_ACTIONS, DENIAL_REASONS)


async def record_new_action(conn, action: str, actor: UUID | None, detail: dict, ip: str | None) -> UUID:
    """증분(20261220_02) 뒤에야 DB 감사 가드가 받는 액션(`policy_update` · `ojt_update` · `golden_export`)의 한 줄.
    DB 가 받지 않으면(42501: 증분 전 가드 거부 또는 감사 `INSERT` 권한 없음) 이 호출만 503 으로 바꿔 부르는 쪽 트랜잭션을 되돌림
    (값 안 바뀜 · 내보내지 않음). 다른 42501 은 전역 처리기 500 그대로."""
    try:
        return await record(conn, action, actor, None, detail, ip)
    except asyncpg.InsufficientPrivilegeError:
        log.error("감사 액션 %s 을 DB 가 받지 않음(증분 20261220_02 전이거나 감사 쓰기 권한 없음)", action,
                  extra={"event": "db.privilege_missing", "trace_id": detail.get("trace_id"), "code": "42501", "action": action})
        raise ApiError(503, "SERVICE_UNAVAILABLE", "이 작업을 기록할 감사 설정이 아직 서버 DB 에 없습니다.") from None


async def record(conn, action: str, actor: UUID | None, target: UUID | None, detail: dict, ip: str | None) -> UUID:
    """한 줄 쓰고 생성된 `log_id` 를 돌려줌. `detail` 에 비밀번호·토큰·해시를 넣지 않음(부르는 쪽 책임)."""
    log_id = await conn.fetchval(
        "INSERT INTO auth_audit_log (action, actor_user_id, target_user_id, detail_json, ip_address)"
        " VALUES ($1, $2, $3, $4::jsonb, $5) RETURNING log_id",
        action, actor, target, json.dumps(detail, ensure_ascii=False), ip)
    # shortcut: 부르는 쪽 트랜잭션이 되돌아가도 센 채로 남음(asyncpg 에 커밋 뒤 알림이 없음), 정확한 수가 필요하면 이 표를 셈
    metrics.audit_written(action, detail.get("reason"))
    return log_id


async def got_answer(conn, actor: UUID, trace_id: str) -> bool:
    """이 사람이 받은 답변인지(`qa_answer`). 사람으로 먼저 좁혀 색인 `idx_auth_audit_log_actor` 를 씀."""
    return await conn.fetchval(
        "SELECT EXISTS (SELECT FROM auth_audit_log WHERE actor_user_id = $1 AND action = 'qa_answer'"
        " AND detail_json->>'trace_id' = $2)", actor, trace_id)


# 받은 답변이 보인 문서의 번호 · 판만. 응답에 내지 않음
SHOWN_DOCS_SQL = """
SELECT shown.doc->>'doc_id' AS doc_id, (shown.doc->>'version_id')::uuid AS version_id, v.doc_version
FROM auth_audit_log a CROSS JOIN LATERAL jsonb_array_elements(a.detail_json->'docs') AS shown(doc)
LEFT JOIN document_version v ON v.version_id = (shown.doc->>'version_id')::uuid
WHERE a.actor_user_id = $1 AND a.action = 'qa_answer' AND a.detail_json->>'trace_id' = $2 AND (shown.doc->>'shown')::boolean
"""


class ShownDoc(NamedTuple):
    doc_id: str
    version_id: UUID
    doc_version: str | None  # 지워진 판이면 없음


async def shown_docs(conn, actor: UUID, trace_id: str) -> tuple[ShownDoc, ...]:
    """이 사람이 받은 답변이 화면에 보인 근거 문서(`qa_answer` 의 `docs`)."""
    return tuple(ShownDoc(*row) for row in await conn.fetch(SHOWN_DOCS_SQL, actor, trace_id))


async def latest_doc_rejections(conn, version_ids: list[UUID]) -> dict[str, dict]:
    """문서별 가장 최근 반려 감사(`doc_reject`, 요청자가 열 수 있는 반려 판 `version_ids` 가운데서 고름). 문서 관리 목록 `view=draft` 용."""
    if not version_ids:
        return {}
    rows = await conn.fetch(
        "SELECT DISTINCT ON (detail_json->>'doc_id')"
        " detail_json->>'doc_id' AS doc_id,"
        " detail_json->>'reason' AS reason,"
        " created_at AS rejected_at"
        " FROM auth_audit_log"
        " WHERE action = 'doc_reject' AND detail_json->>'version_id' = ANY($1::text[])"
        " ORDER BY detail_json->>'doc_id', created_at DESC",
        [str(vid) for vid in version_ids],
    )
    return {r["doc_id"]: {"reason": r["reason"], "rejected_at": r["rejected_at"]} for r in rows}


async def version_rejections(conn, doc_id: str) -> dict[str, dict]:
    """한 문서의 판별 반려 감사(`doc_reject`). 문서 관리 상세 `versions[].rejection` 용."""
    rows = await conn.fetch(
        "SELECT DISTINCT ON (a.detail_json->>'version_id')"
        " a.detail_json->>'version_id' AS version_id,"
        " a.detail_json->>'reason' AS reason,"
        " u.name AS rejected_by,"
        " a.created_at AS rejected_at"
        " FROM auth_audit_log a"
        " LEFT JOIN user_account u ON u.user_id = a.actor_user_id"
        " WHERE a.action = 'doc_reject' AND a.detail_json->>'doc_id' = $1"
        "   AND a.detail_json ? 'version_id'"
        " ORDER BY a.detail_json->>'version_id', a.created_at DESC",
        doc_id,
    )
    return {
        r["version_id"]: {
            "reason": r["reason"],
            "rejected_by": r["rejected_by"],
            "rejected_at": r["rejected_at"],
        }
        for r in rows
    }


async def reject_reason(conn, version_id: UUID) -> str | None:
    """그 판을 반려한 사유(`doc_reject`). 올린 사람의 진행 상태용이라 반려한 사람과 시각은 읽지 않음."""
    return await conn.fetchval(
        "SELECT detail_json->>'reason' FROM auth_audit_log WHERE action = 'doc_reject' AND detail_json->>'version_id' = $1"
        " ORDER BY created_at DESC LIMIT 1", str(version_id))


async def get_audit_log(conn, log_id: UUID) -> dict | None:
    """감사 기록 한 건(`log_id`). 열람 값 되돌리기(7.2)용."""
    row = await conn.fetchrow(
        "SELECT log_id, action, actor_user_id, detail_json::text AS detail_json, created_at"
        " FROM auth_audit_log"
        " WHERE log_id = $1"
        " ORDER BY created_at DESC"
        " LIMIT 1",
        log_id,
    )
    if row is None:
        return None
    return {
        "log_id": row["log_id"],
        "action": row["action"],
        "actor_user_id": row["actor_user_id"],
        "detail": json.loads(row["detail_json"]),
        "created_at": row["created_at"],
    }


async def expiry_recorded(conn, doc_id: str, version_id: UUID, effective_to: str) -> bool:
    """이 종료(판과 종료일이 모두 같음)의 `doc_expire` 가 이미 있는지. 담당자의 "오늘 종료"는 `after.effective_to`, 자동 종료는 `effective_to`.
    종료일을 빼고 판만 보면 종료 뒤 연장 · 되살린 판이 다음에 끝날 때 기록이 빠짐."""
    return await conn.fetchval(
        "SELECT EXISTS (SELECT FROM auth_audit_log WHERE action = 'doc_expire'"
        " AND detail_json->>'doc_id' = $1 AND detail_json->>'version_id' = $2"
        " AND COALESCE(detail_json->>'effective_to', detail_json#>>'{after,effective_to}') = $3)",
        doc_id, str(version_id), effective_to)


class AccountEvent(NamedTuple):
    """계정을 막거나(`deactivate`) 되살린(`reactivate`) 감사 한 줄."""
    user_id: UUID
    at: datetime
    action: str
    reason: str | None


EVER = datetime(1970, 1, 1, tzinfo=UTC)  # `since` 를 가리지 않을 때

# 같은 시각이면 되살린 쪽: 폐기는 확실할 때만 함
LAST_ACCOUNT_EVENTS_SQL = """
SELECT DISTINCT ON (target_user_id) target_user_id, created_at, action, detail_json->>'reason' AS reason
FROM auth_audit_log WHERE action IN ('deactivate', 'reactivate') AND target_user_id IS NOT NULL AND created_at >= $1
  AND ($2::uuid[] IS NULL OR target_user_id = ANY($2))
ORDER BY target_user_id, created_at DESC, (action = 'reactivate') DESC
"""


async def last_account_events(conn, since: datetime, users: Collection[UUID] | None = None) -> list[AccountEvent]:
    """`since` 뒤에 막히거나 되살아난 계정(`users` 를 주면 그 가운데)마다 마지막 한 줄. 퇴사자 폐기와, 지워지는 날을 알리는 계정 찾기용."""
    return [AccountEvent(*row) for row in await conn.fetch(LAST_ACCOUNT_EVENTS_SQL, since, None if users is None else list(users))]


_RESTORE_ACTION_KIND = {
    "doc_approve": "approve",
    "doc_rollback": "rollback",
    "doc_reactivate": "reactivate",
}


async def get_restore_request_audit(conn, job_id: UUID) -> dict | None:
    """복원 작업(`job_id`)을 넣을 때 같은 트랜잭션에서 남긴 요청 감사(6.3 복원 결과 · 같은 요청인지 견줄 때 요청 때 스냅샷 `before` · 바뀔 열람 값 `after` · 되살리기 종료일)."""
    row = await conn.fetchrow(
        "SELECT action, detail_json->>'doc_id' AS doc_id,"
        " detail_json->>'version_id' AS target_version_id, created_at,"
        " detail_json->>'before' AS before, detail_json->>'after' AS after, detail_json->>'effective_to' AS effective_to"
        " FROM auth_audit_log"
        " WHERE action IN ('doc_approve', 'doc_rollback', 'doc_reactivate')"
        "   AND detail_json->>'job_id' = $1"
        " ORDER BY created_at DESC"
        " LIMIT 1",
        str(job_id),
    )
    if row is None:
        return None
    raw_vid = row["target_version_id"]
    try:
        target_vid = UUID(raw_vid) if raw_vid else None
    except ValueError:
        target_vid = None
    return {
        "action": row["action"],
        "kind": _RESTORE_ACTION_KIND[row["action"]],
        "doc_id": row["doc_id"],
        "target_version_id": target_vid,
        "requested_at": row["created_at"],
        "before": json.loads(row["before"]) if row["before"] is not None else None,
        "after": json.loads(row["after"]) if row["after"] is not None else None,
        "effective_to": row["effective_to"],
    }


LOGS_SQL = """
SELECT a.log_id, a.created_at, a.action, a.actor_user_id, u.name AS actor_name, u.dept_code AS actor_dept,
       u.role AS actor_role, a.target_user_id, a.ip_address, a.detail_json::text AS detail_json
FROM auth_audit_log a LEFT JOIN user_account u ON u.user_id = a.actor_user_id
WHERE {where}
ORDER BY a.created_at DESC, a.log_id DESC
LIMIT {size}
"""
_LOG_FILTERS = {
    "action": "a.action = ANY($?::text[])",
    "reason": "a.action = 'acl_denied' AND a.detail_json->>'reason' = ANY($?::text[])",
    "actor_user_id": "a.actor_user_id = $?",
    "target_user_id": "a.target_user_id = $?",
    # 관계와 충돌 쌍은 두 문서의 일이라 상대(`other_doc_id`)로도. 답변은 근거 문서가 목록: 화면에 보이지 않고 LLM 에만 보낸 것도 나오고, 상세의 `shown` · `sent` 로 가림
    # shortcut: 문서 목록에 색인이 없어 기간 안의 줄을 모두 읽음(50만 줄 90일 0.15초), 감사가 훨씬 많아지면 qa_answer 만의 GIN 색인
    "doc_id": "(a.detail_json->>'doc_id' = $? OR a.detail_json->>'other_doc_id' = $? OR (a.action = 'qa_answer'"
              " AND a.detail_json->'docs' @> jsonb_build_array(jsonb_build_object('doc_id', $?::text))))",
    "trace_id": "a.detail_json->>'trace_id' = $?",
}


@dataclass(frozen=True)
class LogQuery:
    """감사 조회 한 번의 조건. `exclude` 는 이번 요청이 남긴 `audit_log_view`, `after` 는 커서의 (시각, log_id)."""
    start: datetime
    end: datetime
    filters: dict
    exclude: UUID
    size: int
    after: tuple[datetime, UUID] | None = None


def _logs_sql(query: LogQuery) -> tuple[str, list]:
    where = Sql("a.created_at >= $? AND a.created_at < $? AND a.log_id <> $?", (query.start, query.end, query.exclude))
    for name, value in query.filters.items():
        condition = _LOG_FILTERS[name]
        where += Sql(" AND " + condition, (value,) * condition.count("$?"))
    if query.after is not None:
        where += Sql(" AND (a.created_at, a.log_id) < ($?, $?)", query.after)
    return render(LOGS_SQL, where=where, size=query.size)


async def fetch_logs(conn, query: LogQuery) -> list:
    sql, args = _logs_sql(query)
    return await conn.fetch(sql, *args)


def iter_logs(conn, query: LogQuery):
    """트랜잭션 안에서 한 묶음씩 읽음(CSV 내려받기)."""
    sql, args = _logs_sql(query)
    return conn.cursor(sql, *args)


_DENIED_TODAY_SQL = """
SELECT EXISTS (SELECT FROM auth_audit_log WHERE actor_user_id = $1 AND action = 'acl_denied' AND created_at >= date_trunc('day', now(), 'Asia/Seoul')
               AND detail_json->>'reason' = $2 AND detail_json->>'access_end_date' = $3)
"""


async def record_once_a_day(conn, actor: UUID, detail: dict, ip: str | None) -> None:
    """종료일이 지난 사람의 막힌 요청(`acl_denied`)은 사람 · 종료일 · 날(한국)마다 한 줄. 호출 한도보다 앞에서 막혀, 되풀이해 부르면 3년 보관하는 표에 끝없이 쌓임.
    같은 사람의 것을 다른 요청이 쓰는 중이면 그쪽에 맡김."""
    async with conn.transaction():
        if not await conn.fetchval("SELECT pg_try_advisory_xact_lock(hashtextextended('account-expired:' || $1::text, 0))", str(actor)):
            return
        if not await conn.fetchval(_DENIED_TODAY_SQL, actor, detail["reason"], detail["access_end_date"]):
            await record(conn, "acl_denied", actor, None, detail, ip)


async def try_record(pool, trace_id: str, action: str, actor: UUID | None, target: UUID | None, detail: dict,
                     ip: str | None) -> None:
    """상태를 바꾸지 않는 기록. 실패해도 예외를 올리지 않음(거절하는 응답을 감사 때문에 막지 않음). 기록 없이는 내보내지 않는 로그인 · 답변에는 쓰지 않음. 원인 글은 남기지 않음:
    asyncpg 오류 글에는 실패한 행의 값이 들 수 있음."""
    try:
        async with pool.acquire() as conn:
            await record(conn, action, actor, target, detail, ip)
    except Exception as e:  # CancelledError 는 BaseException 이라 그대로 올라감
        write_failed(action, trace_id, e)


def write_failed(action: str, trace_id: str, error: Exception) -> None:
    """이벤트 로그에 쓰지 못한 것을 운영 로그로 알림(한 건만 나도 알림 대상). 사용자와 원인 글은 넣지 않음."""
    metrics.audit_lost(action)
    log.error("감사 로그를 쓰지 못함 action=%s %s", action, type(error).__name__,
              extra={"event": "audit.write_failed", "trace_id": trace_id, "code": type(error).__name__})


def writes_lost(lost: list[tuple[str, str]]) -> None:
    """앱을 끌 때 시간 안에 쓰지 못한 (감사 종류, 요청 번호)들. 요청마다 한 줄이라 어느 열람의 기록이 빠졌는지 찾을 수 있음."""
    actions: dict[str, list[str]] = {}
    for action, trace_id in lost:
        metrics.audit_lost(action)
        actions.setdefault(trace_id, []).append(action)
    for trace_id, names in actions.items():
        log.error("앱이 끝날 때까지 감사 로그를 쓰지 못함 action=%s", ",".join(names),
                  extra={"event": "audit.write_failed", "trace_id": trace_id, "code": "SHUTDOWN"})


def client_ip(request: Request) -> str | None:
    """감사 로그의 접속 IP. 지금은 직접 붙은 주소(웹 앞단 뒤의 실제 IP 는 R4-1 회신 뒤)."""
    return request.client.host if request.client else None


# 보관 분기 범위를 읽는 표(허용 목록, 정책 설정화 계획 1.1 C2 · C6 · C7 · D1). 표 이름은 SQL 에 잇지 않고 값으로 넘김
RETENTION_TABLES = ("auth_audit_log", "answer_feedback")
LINEAGE_TABLE = "doc_lineage_event"  # 문서 이력. 옮기는 두 표와 달리 스트리밍이 레이크에 이미 실은 것이라 떼기만 함
# 지금 붙어 있는 정규 파티션 하나하나의 범위 경계(DEFAULT 는 모양이 달라 빠짐). 앱은 "최근 몇 분기" 숫자를 갖지 않고 실제 PG 보관을
# 읽음. 경계는 세션 시간대로 글이 되므로 같은 세션에서 timestamptz 로 되돌림
# shortcut: FROM MINVALUE · TO MAXVALUE 경계의 파티션은 통째로 빠짐(지금 DDL 에 없음), 그런 파티션을 만들면 함께 고침
PARTITIONS_SQL = r"""
SELECT c.relname AS name, bounds[1]::timestamptz AS lo, bounds[2]::timestamptz AS hi
FROM pg_catalog.pg_inherits i
JOIN pg_catalog.pg_class c ON c.oid = i.inhrelid
CROSS JOIN LATERAL regexp_match(pg_catalog.pg_get_expr(c.relpartbound, c.oid),
                                $re$^FOR VALUES FROM \('([^']+)'\) TO \('([^']+)'\)$$re$) AS m(bounds)
WHERE i.inhparent = pg_catalog.to_regclass($1) AND m.bounds IS NOT NULL
ORDER BY lo
"""


async def _partitions(conn, table: str) -> list:
    if table not in (*RETENTION_TABLES, LINEAGE_TABLE):
        raise ValueError(f"보관 범위를 읽지 않는 표: {table}")
    return await conn.fetch(PARTITIONS_SQL, f"public.{table}")


async def partition_ranges(conn, table: str) -> list[tuple[datetime, datetime]]:
    """허용 목록 표에 붙은 정규 범위 파티션마다 `[lo, hi)`(하한 순). 정규 파티션이 없으면 빈 목록."""
    return [(row["lo"], row["hi"]) for row in await _partitions(conn, table)]


async def named_partitions(conn, table: str) -> list[tuple[str, datetime, datetime]]:
    """`partition_ranges` 에 파티션의 이름까지."""
    return [(row["name"], row["lo"], row["hi"]) for row in await _partitions(conn, table)]
