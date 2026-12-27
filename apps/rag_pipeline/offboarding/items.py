"""퇴사자 폐기가 훑는 것: 판 하나, 또는 판이 되지 않은 접수 하나. 만든 차례로 읽음."""
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

PAGE = 50
# 만든 시각은 트랜잭션이 시작한 때라, 훑기 앞에 시작해 뒤에 커밋된 것은 하루 겹쳐 봐야 잡힘(jobs/sweep.py 와 같음)
OVERLAP = timedelta(days=1)

# 처리 중인 접수는 뺌: 원본을 지우면 올린 문서를 잃음. 끝나면 판이 되거나(새로 만든 시각) 접수로 남아 다음 밤에 걸림
_BUSY = "EXISTS (SELECT FROM pipeline_job j WHERE j.intake_id = i.intake_id)"
_ITEMS = f"""
SELECT v.created_at, v.version_id AS item_id, v.doc_id, v.version_id, v.pii_purged_at IS NOT NULL AS redacted, i.intake_id,
       i.object_version_id, i.file_hash, i.source_format, i.original_purged_at IS NOT NULL AS marked
FROM document_version v LEFT JOIN document_intake i ON i.intake_id = v.source_intake_id AND i.kind = 'ingest'
UNION ALL
SELECT i.created_at, i.intake_id, i.doc_lineage_key, NULL, FALSE, i.intake_id, i.object_version_id, i.file_hash, i.source_format,
       i.original_purged_at IS NOT NULL
FROM document_intake i
WHERE i.kind = 'ingest' AND NOT EXISTS (SELECT FROM document_version v WHERE v.source_intake_id = i.intake_id) AND NOT {_BUSY}
"""
PAGE_SQL = f"SELECT * FROM ({_ITEMS}) s WHERE (created_at, item_id) > ($1, $2) ORDER BY created_at, item_id LIMIT {PAGE}"
AGAIN_SQL = f"SELECT * FROM ({_ITEMS}) s WHERE item_id = ANY($1::uuid[]) ORDER BY created_at, item_id"
# 여기까지만 "훑음"으로 적음: 처리 중인 접수는 아직 보지 않았음
LIMIT_SQL = f"SELECT least(now(), min(i.created_at)) FROM document_intake i WHERE i.kind = 'ingest' AND {_BUSY}"
BEFORE_ALL = UUID(int=0)


@dataclass(frozen=True)
class Item:
    created_at: datetime
    item_id: UUID
    doc_id: str  # 원본의 이름도 이것
    version_id: UUID | None  # 판이 되지 않은 접수는 없음
    redacted: bool  # 이미 폐기한 판: 남은 원본 · 보관본은 보지 않고 지움
    intake_id: UUID | None  # 데이터 팩의 판에는 없음
    object_version_id: str | None
    file_hash: str | None
    source_format: str | None
    marked: bool  # 원본을 지웠다고 적음


async def items_after(conn, at: datetime, item_id: UUID = BEFORE_ALL) -> list[Item]:
    return [Item(*row) for row in await conn.fetch(PAGE_SQL, at, item_id)]


async def items_again(conn, ids: Collection[UUID]) -> list[Item]:
    return [Item(*row) for row in await conn.fetch(AGAIN_SQL, list(ids))]
