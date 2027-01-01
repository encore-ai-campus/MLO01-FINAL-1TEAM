"""계정의 새벽 작업(계정 `rag_batch`): 이용 종료일이 지난 계정 끄기(23차 74 · 134줄), 1년이 지난 로그인 기록 지우기(17차 84 · 85줄).
끄고 지우는 규칙과 계정마다의 감사(`deactivate`)는 DB 함수에 있고 여기서는 부르기만 함."""


async def deactivate_expired(conn, tally) -> None:
    """`done` 은 끈 사람 수. 누구인지는 감사에만 남음. 요청은 종료일 다음 날 0시부터 이미 막혀 있어, 이 작업이 늦어도 열리는 것은 없음."""
    tally.done = await conn.fetchval("SELECT public.fn_deactivate_expired_accounts()")


async def purge_login_records(conn, tally) -> None:
    """로그인 모듈의 세션 · 실패 · IP 제한 기록. 365일과 표마다의 기준 시각은 그 모듈의 함수에 있음. 몇 건인지는 함수가 알려 주지 않아 `done` 은 0.
    그 모듈의 스키마가 없는 서버에는 지울 것이 없음: 밤마다 거짓 경보를 내지 않고 결과 줄에 적음. 스키마는 있는데 함수나 권한이 없으면 실패로 알림."""
    if not await conn.fetchval("SELECT to_regnamespace('upmutok_auth') IS NOT NULL"):
        tally.more["login_module"] = "absent"
        return
    await conn.execute("SELECT upmutok_auth.purge_expired_records()")
