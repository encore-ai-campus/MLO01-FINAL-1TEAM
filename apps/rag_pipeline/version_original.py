"""반려된 판을 올린 파일 그대로 받음: 반려하면 걸린 개인정보가 모두 가려져, 고칠 사람은 원본을 봐야 함(docs/api/ingestion_uploads.md).

받는 사람은 바뀐 글 받기와 같은 판정(`rag_shared.version_lookup.version_to_rework`)이 정함. 원천 저장소를 읽을 수 있는 접수 앱에 둠.
"""
import asyncio
from collections.abc import Mapping
from typing import Any
from uuid import UUID

import asyncpg

from rag_pipeline.original import unpack
from rag_pipeline.server_check import ORIGINAL
from rag_pipeline.storage import (
    OriginalStore,
    StorageAddressError,
    StorageContentError,
    StorageError,
    StorageNotFoundError,
    StorageTransientError,
    VersionRef,
)
from rag_shared import audit
from rag_shared.errors import UNAVAILABLE_MESSAGE, ApiError
from rag_shared.policy.version_access import DocAccess, review_level
from rag_shared.upload_formats import MARKDOWN
from rag_shared.version_lookup import not_found, review_version_changed, version_to_rework
from rag_shared.view_audit import Opened

VIA = "version_original"  # 감사의 경로
RECEIPT_SQL = """
SELECT i.object_uri, i.object_version_id, i.file_hash
FROM document_version v JOIN document_intake i ON i.intake_id = v.source_intake_id
WHERE v.version_id = $1 AND i.object_version_id IS NOT NULL AND i.object_version_id <> 'null'
  AND i.file_hash IS NOT NULL AND i.original_gone_at IS NULL
"""


async def find(pool, who: DocAccess, doc_id: str, version_id: UUID) -> tuple[Opened, Mapping[str, Any]]:
    """(감사에 적을 것, 접수 기록에 적힌 원본의 자리). 볼 수 없으면 `Unseen`."""
    async with pool.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
        doc, target = await version_to_rework(conn, who, doc_id, version_id)
        receipt = await conn.fetchrow(RECEIPT_SQL, version_id)
    if target["pii_purged_at"] is not None:
        raise not_found()
    if target["version_status"] != "rejected":
        raise review_version_changed(target["version_status"])
    if receipt is None:
        raise not_found()
    return Opened(doc_id, doc["dept_owner"], version_id, target["doc_version"], review_level(doc, target), VIA), receipt


async def read(store: OriginalStore, receipt: Mapping[str, Any], timeout_s: float, servers=None) -> tuple[str, bytes]:
    """(형식, 파일). 바꾼 형식은 올린 바이트 그대로, Markdown 은 저장한 글 그대로(화면 입력으로 올렸으면 서버가 쓴 머리말이 있음)."""
    try:
        async with asyncio.timeout(timeout_s):
            data = await asyncio.to_thread(store.read_version, VersionRef(receipt["object_uri"], receipt["object_version_id"]), receipt["file_hash"])
        original = unpack(data)
    except (StorageNotFoundError, StorageAddressError):
        raise not_found() from None
    except (StorageError, StorageContentError, ValueError, TimeoutError) as e:
        if servers is not None and isinstance(e, (StorageTransientError, TimeoutError)):
            servers.suspect(ORIGINAL)
        raise ApiError(503, "SERVICE_UNAVAILABLE", "원본 저장소에서 읽지 못했습니다. 잠시 뒤 다시 시도해 주세요.") from e
    return original.source_format, data if original.source_format == MARKDOWN else original.file


async def run_store(state, timeout_s: float, call):
    """저장소 호출을 제한 시간 안에 실행하고, 일시 오류·시간 초과 시 원본 저장소를 의심 상태로 표시합니다."""
    try:
        async with asyncio.timeout(timeout_s):
            return await asyncio.to_thread(call)
    except (StorageTransientError, TimeoutError):
        if (states := getattr(state, "servers", None)) is not None:
            states.suspect(ORIGINAL)
        raise


async def record_view(pool, actor: UUID, detail: dict[str, Any], ip: str | None) -> None:
    """반려 원본 열람 감사(`doc_view`)를 제한 시간 안에 기록하며, 실패 시 503으로 닫습니다."""
    try:
        async with asyncio.timeout(5.0), pool.acquire() as conn:
            await audit.record_new_action(conn, "doc_view", actor, detail, ip)
    except (asyncpg.PostgresError, OSError, TimeoutError) as e:
        audit.write_failed("doc_view", detail["trace_id"], e)
        raise ApiError(503, "SERVICE_UNAVAILABLE", UNAVAILABLE_MESSAGE) from e
