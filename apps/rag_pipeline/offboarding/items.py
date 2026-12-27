"""퇴사자 폐기가 훑는 것: 판 하나, 또는 판이 되지 않은 접수 하나. 만든 차례로 읽음. 접수가 없는 판(데이터 팩의 공급본)은 뺌(경계 계약 5.5)."""
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

PAGE = 50
# 만든 시각은 트랜잭션이 시작한 때라, 한 바퀴를 시작하기 앞에 시작해 뒤에 커밋된 것은 다음 바퀴가 하루 겹쳐 봐야 잡힘(jobs/sweep.py 와 같음)
OVERLAP = timedelta(days=1)

# 처리 중인 접수는 뺌: 원본을 지우면 올린 문서를 잃음. 끝나면 판이 되거나(새로 만든 시각) 접수로 남아 다음 바퀴에 걸림
_BUSY = "EXISTS (SELECT FROM pipeline_job j WHERE j.intake_id = i.intake_id)"
_ITEMS = f"""
SELECT v.created_at, v.version_id AS item_id, v.doc_id, i.doc_lineage_key AS lineage, v.version_id, v.pii_purged_at IS NOT NULL AS redacted, i.intake_id,
       i.object_version_id, i.file_hash, i.original_gone_at IS NOT NULL AS marked
FROM document_version v JOIN document_intake i ON i.intake_id = v.source_intake_id AND i.kind = 'ingest'
UNION ALL
SELECT i.created_at, i.intake_id, i.doc_lineage_key, i.doc_lineage_key, NULL, FALSE, i.intake_id, i.object_version_id, i.file_hash,
       i.original_gone_at IS NOT NULL
FROM document_intake i
WHERE i.kind = 'ingest' AND NOT EXISTS (SELECT FROM document_version v WHERE v.source_intake_id = i.intake_id) AND NOT {_BUSY}
"""
PAGE_SQL = f"SELECT * FROM ({_ITEMS}) s WHERE (created_at, item_id) > ($1, $2) ORDER BY created_at, item_id LIMIT {PAGE}"
REMAINING_SQL = f"SELECT count(*) FROM ({_ITEMS}) s WHERE (created_at, item_id) > ($1, $2)"
AGAIN_SQL = f"SELECT * FROM ({_ITEMS}) s WHERE item_id = ANY($1::uuid[]) ORDER BY created_at, item_id"
# 지금 시작하는 바퀴가 모두 보는 끝: 처리 중인 접수는 지나친 뒤에 끝날 수 있음
LAP_FROM_SQL = f"SELECT least(now(), min(i.created_at)) FROM document_intake i WHERE i.kind = 'ingest' AND {_BUSY}"
# 값이 든 문서를 셀 때 읽는 글. 조각의 글은 판의 글에서 나온 것이라 보지 않음
TEXTS_SQL = """
SELECT v.doc_id, v.created_at, v.raw_markdown, v.source_org, v.source_url
FROM document_version v JOIN document_intake i ON i.intake_id = v.source_intake_id AND i.kind = 'ingest'
"""
BEFORE_ALL = UUID(int=0)
type Position = tuple[datetime, UUID]


@dataclass(frozen=True)
class Item:
    created_at: datetime
    item_id: UUID
    doc_id: str
    lineage: str  # 원본의 이름. 한 건씩 올린 것은 문서 번호와 같고, 일괄 이관은 `batch/<경로>`(경계 계약 1.3)
    version_id: UUID | None  # 판이 되지 않은 접수는 없음
    redacted: bool  # 이미 폐기한 판: 남은 원본 · 보관본은 보지 않고 지움
    intake_id: UUID
    object_version_id: str | None
    file_hash: str | None
    marked: bool  # 원본이 저장소에 없다고 적음: 폐기로 지웠거나, 잃은 것을 사람이 확인함(store_move gone)

    @property
    def position(self) -> Position:
        return self.created_at, self.item_id


async def items_after(conn, position: Position) -> list[Item]:
    return [Item(*row) for row in await conn.fetch(PAGE_SQL, *position)]


async def items_again(conn, ids: Collection[UUID]) -> list[Item]:
    return [Item(*row) for row in await conn.fetch(AGAIN_SQL, list(ids))]
