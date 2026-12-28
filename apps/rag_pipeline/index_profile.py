"""지금 색인을 만든 쪼개기 숫자(`pipeline_checkpoint('index-profile')`). 첫 조각을 넣는 트랜잭션이 회사 설정의 값으로 적고, 그 뒤로는 이 값으로 쪼갬."""
from rag_shared.index_lock import HAS_CHUNKS, lock_index_profile
from rag_shared.policy_settings import read_policy
from rag_shared.policy_settings.index_profile import DEFAULT_INDEX_PROFILE, Chunking, IndexProfile

CHECKPOINT = "index-profile"
READ_SQL = (f"SELECT {HAS_CHUNKS} AS has_chunks,"
            f" (SELECT metadata_json::text FROM pipeline_checkpoint WHERE pipeline_name = '{CHECKPOINT}') AS saved")
SAVE_SQL = f"""
INSERT INTO pipeline_checkpoint (pipeline_name, metadata_json) VALUES ('{CHECKPOINT}', $1::jsonb)
ON CONFLICT (pipeline_name) DO UPDATE SET metadata_json = EXCLUDED.metadata_json, last_processed_at = now()
"""


async def _read(conn) -> tuple[Chunking | None, Chunking]:
    """(적힌 값, 쓸 값). 조각은 있는데 적힌 것이 없으면 이 기록이 생기기 전의 조각이고, 그때는 기본값뿐이었음."""
    row = await conn.fetchrow(READ_SQL)
    saved = IndexProfile.model_validate_json(row["saved"]).chunking if row["saved"] else None
    if row["has_chunks"]:
        return saved, saved or DEFAULT_INDEX_PROFILE.chunking
    return saved, (await read_policy(conn, "index_profile")).chunking


async def in_use(conn) -> Chunking:
    """지금 쪼갤 숫자. 틀린 설정 값이면 `ValueError`."""
    return (await _read(conn))[1]


async def settle(conn, used: Chunking | None = None) -> bool:
    """조각을 넣는 트랜잭션 안에서 넣기 앞에 부름. `used` 로 쪼갠 사이 숫자가 바뀌었으면 거짓이고, 부르는 쪽은 다시 쪼갬. 이미 쪼갠 것을
    그대로 넣는 쪽(보관본)은 `used` 없이 부름."""
    await lock_index_profile(conn, shared=True)
    saved, now = await _read(conn)
    if used not in (None, now):
        return False
    if saved != now:
        await conn.execute(SAVE_SQL, IndexProfile(chunking=now).model_dump_json())
    return True
