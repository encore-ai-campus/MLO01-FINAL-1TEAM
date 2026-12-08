"""서버 쪽 이름. 이벤트 로그 쓰기는 두 앱이 같이 쓰도록 `rag_shared.audit` 에 있습니다(같은 객체)."""
from rag_shared.audit import client_ip, record, try_record  # noqa: F401


async def record_login(conn, user_id, trace_id: str | None, ip: str) -> None:
    """Write the v2.2 login audit in the same transaction as session issuance."""
    await conn.execute("SELECT upmutok_auth.record_login($1, $2, $3)", user_id, trace_id, ip)
