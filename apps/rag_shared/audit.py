"""이벤트 로그(`auth_audit_log`) 쓰기와 문서 관리용 감사 읽기 — 서버와 파이프라인 앱이 같이 씀(audit.md, architecture.md 7.3).
`auth_audit_log` SQL 은 정적 검사(`test_static.py`)에 따라 이 파일에만 두며, 문서 관리용 읽기 도우미(`latest_doc_rejections`·`version_rejections`·`get_audit_log`·`get_restore_request_audit`)와 감사 조회 화면의 읽기(`partition_ranges`·`fetch_logs`·`iter_logs`)도 여기에 둡니다. 내 가입 신청의 마지막 메시지는 해당 기능 구현 때 정리합니다.

`record` 는 부르는 쪽의 트랜잭션 연결로 씁니다: 감사와 같이 바뀌는 쓰기는 같은 트랜잭션이라 감사를 못 쓰면 변경도 되돌아갑니다.
`try_record` 는 상태를 바꾸지 않는 기록(`login`·`acl_denied`·`doc_view`)용입니다: 쓰지 못해도 요청을 진행하고 서버 로그에 코드·trace_id 만 남깁니다.
"""
import json
import logging
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from starlette.requests import Request

from rag_shared.sql import Sql, render

log = logging.getLogger(__name__)


async def record(conn, action: str, actor: UUID | None, target: UUID | None, detail: dict, ip: str | None) -> UUID:
    """한 줄 쓰고 생성된 `log_id` 를 돌려줌. `detail` 에 비밀번호·토큰·해시를 넣지 않음(부르는 쪽 책임)."""
    return await conn.fetchval(
        "INSERT INTO auth_audit_log (action, actor_user_id, target_user_id, detail_json, ip_address)"
        " VALUES ($1, $2, $3, $4::jsonb, $5) RETURNING log_id",
        action, actor, target, json.dumps(detail, ensure_ascii=False), ip)


async def latest_doc_rejections(conn, doc_ids: list[str]) -> dict[str, dict]:
    """문서별 가장 최근 반려 감사(`doc_reject`). 문서 관리 목록 `view=draft` 용."""
    if not doc_ids:
        return {}
    rows = await conn.fetch(
        "SELECT DISTINCT ON (detail_json->>'doc_id')"
        " detail_json->>'doc_id' AS doc_id,"
        " detail_json->>'reason' AS reason,"
        " created_at AS rejected_at"
        " FROM auth_audit_log"
        " WHERE action = 'doc_reject' AND detail_json->>'doc_id' = ANY($1::text[])"
        " ORDER BY detail_json->>'doc_id', created_at DESC",
        doc_ids,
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


_RESTORE_ACTION_KIND = {
    "doc_approve": "approve",
    "doc_rollback": "rollback",
    "doc_reactivate": "reactivate",
}


async def get_restore_request_audit(conn, job_id: UUID) -> dict | None:
    """복원 작업(`job_id`)을 넣을 때 같은 트랜잭션에서 남긴 요청 감사(6.3 복원 결과 · 같은 요청인지 견줄 때 요청 때 스냅샷 `before` · 되살리기 종료일)."""
    row = await conn.fetchrow(
        "SELECT action, detail_json->>'doc_id' AS doc_id,"
        " detail_json->>'version_id' AS target_version_id, created_at,"
        " detail_json->>'before' AS before, detail_json->>'effective_to' AS effective_to"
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
        "effective_to": row["effective_to"],
    }


# 감사 조회(audit_logs.md 2 · 3절). 경계는 세션 시간대로 글이 되므로 같은 세션에서 timestamptz 로 되돌림. DEFAULT 는 빠짐
PARTITIONS_SQL = r"""
SELECT bounds[1]::timestamptz AS lo, bounds[2]::timestamptz AS hi
FROM pg_catalog.pg_inherits i
JOIN pg_catalog.pg_class c ON c.oid = i.inhrelid
CROSS JOIN LATERAL regexp_match(pg_catalog.pg_get_expr(c.relpartbound, c.oid),
                                $re$^FOR VALUES FROM \('([^']+)'\) TO \('([^']+)'\)$$re$) AS m(bounds)
WHERE i.inhparent = 'public.auth_audit_log'::regclass AND m.bounds IS NOT NULL
"""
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
    "doc_id": "a.detail_json->>'doc_id' = $?",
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


async def partition_ranges(conn) -> list[tuple[datetime, datetime]]:
    """`auth_audit_log` 에 붙은 정규 범위 파티션의 `[lo, hi)`."""
    return [(row["lo"], row["hi"]) for row in await conn.fetch(PARTITIONS_SQL)]


def _logs_sql(query: LogQuery) -> tuple[str, list]:
    where = Sql("a.created_at >= $? AND a.created_at < $? AND a.log_id <> $?", (query.start, query.end, query.exclude))
    for name, value in query.filters.items():
        where += Sql(" AND " + _LOG_FILTERS[name], (value,))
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


async def try_record(pool, trace_id: str, action: str, actor: UUID | None, target: UUID | None, detail: dict,
                     ip: str | None) -> None:
    """상태를 바꾸지 않는 기록. 실패해도 예외를 올리지 않음(로그인·답변을 감사 때문에 막지 않음). 원인 글은 남기지 않음:
    asyncpg 오류 글에는 실패한 행의 값이 들 수 있음."""
    try:
        async with pool.acquire() as conn:
            await record(conn, action, actor, target, detail, ip)
    except Exception as e:  # CancelledError 는 BaseException 이라 그대로 올라감
        log.error("감사 로그를 쓰지 못함 action=%s %s", action, type(e).__name__,
                  extra={"event": "audit.write_failed", "trace_id": trace_id, "code": type(e).__name__})


def client_ip(request: Request) -> str | None:
    """감사 로그의 접속 IP. 지금은 직접 붙은 주소(웹 앞단 뒤의 실제 IP 는 R4-1 회신 뒤)."""
    return request.client.host if request.client else None
