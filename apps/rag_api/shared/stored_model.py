"""저장된 벡터가 이 서버의 임베딩 모델의 것인지(경계 계약 3.5). 다르면 질문의 벡터와 견줄 수 없으므로 벡터 채널을 닫고 키워드로만 찾음.

시작할 때 임베딩 서버를 확인하는 것만으로는 모름: 서버와 기준이 둘 다 옛 모델이면 통과함. 교체한 적이 없으면(기록 없음) 하는 일이 없음.
"""
import logging

import asyncpg

from rag_api.shared.embed_egress import PolicyCheckedEmbedder

log = logging.getLogger(__name__)
IN_PROGRESS, OTHER_MODEL = "SWAP_IN_PROGRESS", "OTHER_MODEL"
WHY = {IN_PROGRESS: "임베딩 모델을 바꾸는 중이라", OTHER_MODEL: "저장된 벡터가 이 서버의 임베딩 모델(EMBED_REFERENCE_PATH)의 것이 아니라"}
STORED_SQL = "SELECT reference_sha256, in_progress FROM fn_stored_embedding_model()"


async def _why_closed(conn, reference_sha256: str) -> str | None:
    row = await conn.fetchrow(STORED_SQL)
    if row is None:
        return None
    if row["in_progress"]:
        return IN_PROGRESS
    return None if row["reference_sha256"] == reference_sha256 else OTHER_MODEL


async def follow_stored_model(conn, embedder: PolicyCheckedEmbedder, reference_sha256: str, at_start: bool = False) -> None:
    """벡터 채널을 닫거나 다시 엶. 까닭이 바뀔 때만 로그 한 줄. 읽지 못하면 앞의 상태 그대로."""
    try:
        why = await _why_closed(conn, reference_sha256)
    except asyncpg.UndefinedFunctionError:  # 증분 20261231_01 이 없는 DB
        return
    except asyncpg.InsufficientPrivilegeError as e:
        if at_start:
            log.warning("저장된 벡터의 모델을 볼 권한이 없어 확인하지 않음", extra={"event": "startup.stored_model_unreadable", "code": e.sqlstate})
        return
    if why == embedder.closed:
        return
    embedder.closed = why
    if why:
        log.error("%s 벡터 채널을 닫고 키워드로만 찾음", WHY[why], extra={"event": "search.vector_closed", "code": why})
    else:
        log.warning("저장된 벡터가 다시 이 서버의 모델의 것이라 벡터 채널을 엶", extra={"event": "search.vector_opened"})
