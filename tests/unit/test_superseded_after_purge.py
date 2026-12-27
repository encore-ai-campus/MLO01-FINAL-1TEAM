"""원본을 지운 판이 있어도 다음 업로드가 건너뛰어지지 않는지(경계 계약 4.10, pipeline.md §4.4 3). 지운 판은 저장소에 차례가 없어 접수한 차례로 견줌."""
import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from rag_pipeline.worker import Worker
from rag_shared.current_version import KST

NOW = datetime(2027, 1, 5, 9, tzinfo=KST)
EARLIER, LATER = NOW - timedelta(days=3), NOW + timedelta(minutes=1)


@pytest.mark.parametrize("version, purged, accepted_at, order, superseded", [
    ("old", True, EARLIER, ["mine"], False),  # 폐기 뒤에 올린 새 판
    ("old", False, EARLIER, ["mine"], True),  # 폐기하지 않았는데 없으면 앞서처럼 더 새 판으로 봄
    ("new", True, LATER, ["mine"], True),  # 늦게 처리된 옛 판이 폐기된 새 판을 덮지 않음
    ("old", True, EARLIER, ["mine", "old"], False),  # 지운다고 적었지만 아직 있음: 저장소의 차례
    ("new", True, EARLIER, ["new", "mine"], True),
])
def test_a_removed_original_counts_by_when_it_was_accepted(version, purged, accepted_at, order, superseded):
    async def fetch(sql, *args):
        return [{"object_version_id": version, "purged": purged, "accepted_at": accepted_at}]

    worker = Worker(pool=None, original_store=None, embedder=None, tok=None)
    job = SimpleNamespace(lineage="IT-FIN-001", object_version="mine", accepted_at=NOW, trace_id="t")
    assert asyncio.run(worker._superseded(SimpleNamespace(fetch=fetch), job, order)) is superseded
