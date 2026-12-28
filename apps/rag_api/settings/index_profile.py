"""쪼개는 숫자(`index_profile`)의 저장: 사내 문서 조각이 생긴 뒤에는 바꾸지 못함(경계 계약 5.3)."""
from rag_api.documents.admin.common import _conflict
from rag_shared.index_lock import HAS_CHUNKS, lock_index_profile
from rag_shared.policy_settings import read_policy


async def check_saved(conn, key: str, after: dict) -> None:
    """저장 트랜잭션 안에서. 첫 조각을 넣는 트랜잭션과 줄을 섬. 지금 값 그대로의 저장은 막지 않음."""
    if key != "index_profile":
        return
    await lock_index_profile(conn, shared=False)
    if after != (await read_policy(conn, key)).model_dump(mode="json") and await conn.fetchval(f"SELECT {HAS_CHUNKS}"):
        raise _conflict("REINDEX_REQUIRED", "이미 쪼갠 사내 문서가 있어 쪼개는 숫자를 바꿀 수 없습니다. 모든 문서를 다시 쪼개야 바꿀 수 있습니다.")
