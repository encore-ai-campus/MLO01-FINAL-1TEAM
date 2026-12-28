"""쪼개는 숫자(`index_profile`)를 바꾸는 저장과 조각을 넣는 트랜잭션이 줄 서는 자리(경계 계약 1.3 `pipeline_checkpoint`)."""

INDEX_LOCK = "index-profile"  # 이 DB 안에서
HAS_CHUNKS = "(EXISTS (SELECT FROM chunk) OR EXISTS (SELECT FROM chunk_history))"  # 사내 문서 조각이 하나라도 있는지. 법령은 세지 않음


async def lock_index_profile(conn, *, shared: bool) -> None:
    """트랜잭션이 끝날 때까지. 조각을 넣는 쪽은 `shared`: 서로는 기다리지 않고 저장과만 줄 섬. 조각이 있는지는 잡은 뒤에 봄."""
    lock = "pg_advisory_xact_lock_shared" if shared else "pg_advisory_xact_lock"
    await conn.execute(f"SELECT {lock}(1, hashtext($1))", INDEX_LOCK)
