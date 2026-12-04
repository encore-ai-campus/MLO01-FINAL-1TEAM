"""Team registration and administrator approval using the v2.2 account tables."""
from uuid import UUID

from asyncpg import UniqueViolationError

from rag_shared.errors import ApiError


async def register(pool, actor_id, login_id, name, address):
    try:
        row = await pool.fetchrow(
            """WITH manager AS (
                   SELECT user_id, dept_code FROM public.user_account
                   WHERE user_id = $1 AND status = 'active' AND role = 'dept_manager'
                   FOR UPDATE
               ), account AS (
                   INSERT INTO public.user_account (login_id, name, requested_dept_code)
                   SELECT $2, $3, d.dept_code
                   FROM manager AS m
                   JOIN public.department AS d ON d.dept_code = m.dept_code AND d.is_active
                   RETURNING user_id, login_id, status, requested_dept_code
               ), log AS (
                   INSERT INTO public.auth_audit_log
                       (actor_user_id, target_user_id, action, detail_json, ip_address)
                   SELECT m.user_id, a.user_id, 'signup',
                          jsonb_build_object('status', a.status, 'requested_dept_code', a.requested_dept_code), $4
                   FROM account AS a CROSS JOIN manager AS m
               )
               SELECT * FROM account""",
            actor_id, login_id, name, address,
        )
    except UniqueViolationError as exc:
        if exc.constraint_name != "user_account_login_id_key":
            raise
        raise ApiError(409, "LOGIN_ID_EXISTS", "이미 사용 중인 아이디입니다.") from None
    if not row:
        raise ApiError(403, "REGISTRATION_NOT_ALLOWED", "현재 소속 부서에 계정을 등록할 수 없습니다.")
    return dict(row)


async def pending_accounts(pool):
    rows = await pool.fetch(
        """SELECT user_id, login_id, name, requested_dept_code
           FROM public.user_account
           WHERE status = 'pending' AND auth_provider = 'local'
           ORDER BY login_id"""
    )
    return [dict(row) for row in rows]


async def approve(pool, actor_id, target_id: UUID, dept_code, role, address):
    row = await pool.fetchrow(
        """WITH admin AS (
               SELECT user_id FROM public.user_account
               WHERE user_id = $1 AND user_id <> $2 AND status = 'active' AND role = 'admin'
               FOR UPDATE
           ), account AS (
               UPDATE public.user_account AS a
               SET status = 'active', dept_code = d.dept_code, role = $4,
                   approved_by = admin.user_id, approved_at = CURRENT_TIMESTAMP
               FROM admin
               JOIN public.department AS d ON d.dept_code = $3 AND d.is_active
               WHERE a.user_id = $2 AND a.status = 'pending'
                 AND a.auth_provider = 'local'
               RETURNING a.user_id, a.login_id, a.approved_by, a.status, a.dept_code, a.role
           ), log AS (
               INSERT INTO public.auth_audit_log
                   (actor_user_id, target_user_id, action, detail_json, ip_address)
               SELECT approved_by, user_id, 'approve',
                      jsonb_build_object('from_status', 'pending', 'to_status', status,
                                         'dept_code', dept_code, 'role', role), $5
               FROM account
           )
           SELECT user_id, login_id, status, dept_code, role FROM account""",
        actor_id, target_id, dept_code, role, address,
    )
    if not row:
        raise ApiError(409, "APPROVAL_NOT_AVAILABLE", "대기 계정과 활성 부서를 다시 확인해 주세요.")
    return dict(row)
