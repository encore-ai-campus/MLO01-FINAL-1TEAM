"""시험 파일들이 함께 쓰는 세션 DB 의 권한과 설정을, 파일이 끝나면 처음대로 돌림. 남으면 뒤의 파일이 차례에 따라 실패하거나 없는 권한을 못 알아챔."""
import asyncpg

RIGHTS_SQL = """
WITH held AS (
    SELECT format('%s ON TABLE %s', a.privilege_type, c.oid::regclass) AS what, a.grantee
    FROM pg_class c, aclexplode(coalesce(c.relacl, acldefault('r', c.relowner))) a
    WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r', 'p', 'v')
    UNION ALL
    SELECT format('%s (%I) ON TABLE %s', a.privilege_type, t.attname, c.oid::regclass), a.grantee
    FROM pg_attribute t JOIN pg_class c ON c.oid = t.attrelid, aclexplode(t.attacl) a
    WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r', 'p', 'v') AND NOT t.attisdropped
    UNION ALL
    SELECT format('%s ON FUNCTION %s', a.privilege_type, p.oid::regprocedure), a.grantee
    FROM pg_proc p, aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) a
    WHERE p.pronamespace = 'public'::regnamespace AND p.prokind = 'f'
)
SELECT what, CASE grantee WHEN 0 THEN 'PUBLIC' ELSE grantee::regrole::text END AS who FROM held
"""
SETTINGS_SQL = "SELECT coalesce(jsonb_agg(s ORDER BY setting_key), '[]')::text FROM public.system_setting s"


async def _rights(conn) -> set[tuple[str, str]]:
    return {(row["what"], row["who"]) for row in await conn.fetch(RIGHTS_SQL)}


async def look(dsn: str) -> tuple[set[tuple[str, str]], str]:
    conn = await asyncpg.connect(dsn)
    try:
        return await _rights(conn), await conn.fetchval(SETTINGS_SQL)
    finally:
        await conn.close()


async def put_back(dsn: str, before: tuple[set[tuple[str, str]], str]) -> None:
    rights, settings = before
    conn = await asyncpg.connect(dsn)
    try:
        async with conn.transaction():
            for what, who in await _rights(conn) - rights:
                await conn.execute(f"REVOKE {what} FROM {who}")
            for what, who in rights - await _rights(conn):  # 표의 권한을 거두면 열의 권한도 사라지므로 다시 읽음
                await conn.execute(f"GRANT {what} TO {who}")
            if await conn.fetchval(SETTINGS_SQL) != settings:
                await conn.execute("SET LOCAL session_replication_role = replica")  # 판 번호까지 그대로
                await conn.execute("DELETE FROM public.system_setting")
                await conn.execute("INSERT INTO public.system_setting SELECT * FROM jsonb_populate_recordset(NULL::public.system_setting, $1::jsonb)", settings)
    finally:
        await conn.close()
