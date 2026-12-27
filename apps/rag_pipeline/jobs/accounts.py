"""이용 종료일이 지난 계정 끄기(23차 74 · 134줄, 계정 `rag_batch`). 끄는 규칙과 계정마다의 감사(`deactivate`)는 DB 함수에 있고 여기서는 부르기만 함."""


async def deactivate_expired(conn, tally) -> None:
    """`done` 은 끈 사람 수. 누구인지는 감사에만 남음. 요청은 종료일 다음 날 0시부터 이미 막혀 있어, 이 작업이 늦어도 열리는 것은 없음."""
    tally.done = await conn.fetchval("SELECT public.fn_deactivate_expired_accounts()")
